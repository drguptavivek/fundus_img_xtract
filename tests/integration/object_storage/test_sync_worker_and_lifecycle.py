"""Integration tests for Phase 4: async s3_sync outbox, generation fencing, INV-1/INV-5, deletes, and backfill."""
from __future__ import annotations

import base64
import io
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image

from auth.utils import utcnow
from models import (
    BASE_DIR,
    DR_PDF_DIR,
    DiabeticRetinopathyReport,
    DirectImageUpload,
    EncounterSetImage,
    PatientEncounters,
    Project,
    S3SyncStatus,
    ZipFile,
)
from object_storage.service import create_storage_config, set_project_storage_binding, toggle_config_active
from object_storage.sync_service import (
    bump_row_generation_and_clear_variants,
    cancel_pending_uploads_for_row,
    enqueue_delete_for_row,
    enqueue_sync,
    execute_sync_delete,
    execute_sync_upload,
    scan_or_enqueue_backfill,
    sweep_outbox_items,
)


@pytest.fixture(autouse=True)
def _master_key(monkeypatch):
    monkeypatch.setenv("S3_ENCRYPTION_KEY", base64.b64encode(os.urandom(32)).decode("ascii"))
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k1")


class _FakeS3Store:
    """In-memory single-object S3/GCS simulator (enforces no batch delete_objects)."""

    def __init__(self):
        self.objects: dict[tuple[str, str], dict] = {}
        self.deleted: list[tuple[str, str]] = []

    def put_object(self, **kwargs):
        bucket = kwargs["Bucket"]
        key = kwargs["Key"]
        body = kwargs["Body"]
        self.objects[(bucket, key)] = {
            "body": body,
            "content_type": kwargs.get("ContentType"),
            "cache_control": kwargs.get("CacheControl"),
            "metadata": kwargs.get("Metadata", {}),
        }
        return {"ETag": '"fake-etag"'}

    def delete_object(self, **kwargs):
        bucket = kwargs["Bucket"]
        key = kwargs["Key"]
        self.deleted.append((bucket, key))
        self.objects.pop((bucket, key), None)
        return {}


def _make_jpeg_with_exif() -> bytes:
    img = Image.new("RGB", (32, 32), color=(120, 40, 20))
    exif = img.getexif()
    exif[0x010E] = "PATIENT_NAME_SENSITIVE_PII"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    raw = buf.getvalue()
    assert b"PATIENT_NAME_SENSITIVE_PII" in raw
    return raw


def test_enqueue_upload_inv1_exif_strip_generation_fence_and_orphan_cleanup(
    db_session, core_test_data, admin_user, tmp_path
):
    fake_s3 = _FakeS3Store()
    lab_unit = db_session.merge(core_test_data["lab_unit"])
    hospital = db_session.merge(core_test_data["hospital"])

    g_cfg = create_storage_config(
        db_session,
        actor_user_id=admin_user.id,
        scope="global",
        name=f"Sync Global {uuid4().hex[:6]}",
        provider="gcp",
        bucket_name="sync-global-bkt",
        region="asia-south1",
        access_key="AK",
        secret_key="SK",
        set_default_global=True,
    )

    project = Project(title=f"Sync Proj {uuid4().hex[:6]}", code=f"SP{uuid4().hex[:6]}".upper())
    db_session.add(project)
    db_session.flush()

    enc = PatientEncounters(
        name="Sync Patient",
        patient_id=f"MRN-{uuid4().hex[:6]}",
        capture_date="2026-12-17",
        project_id=project.id,
        lab_unit_id=lab_unit.id,
    )
    db_session.add(enc)
    db_session.flush()

    # Create a real temp image under BASE_DIR / files / encounter_sets / _pytest_sync_<uuid>
    folder_rel = f"files/encounter_sets/_pytest_sync_{uuid4().hex[:8]}"
    folder_abs = BASE_DIR / folder_rel
    folder_abs.mkdir(parents=True, exist_ok=True)
    orig_path = folder_abs / "fundus_orig.jpg"
    orig_path.write_bytes(_make_jpeg_with_exif())

    try:
        esi = EncounterSetImage(
            uuid=str(uuid4()),
            patient_encounter_id=enc.id,
            spatial_position=1,
            original_filename="fundus_orig.jpg",
            folder_rel=folder_rel,
            project_id=project.id,
            hospital_id=hospital.id,
        )
        db_session.add(esi)
        db_session.flush()

        # 1. Enqueue original -> pins to default global and generation=1
        outbox = enqueue_sync(db_session, esi, "original", dispatch_after_commit=False)
        assert outbox is not None
        assert outbox.status == "pending"
        assert outbox.s3_config_id == g_cfg.id
        assert outbox.target_generation == 1
        assert esi.s3_config_id == g_cfg.id

        # 2. Execute upload -> strips EXIF (INV-1), uploads .g1.jpg, publishes key
        res = execute_sync_upload(db_session, outbox.id, s3_client=fake_s3)
        assert res["status"] == "success"
        assert res["object_key"].endswith("fundus_orig.g1.jpg")
        db_session.refresh(esi)
        assert esi.s3_object_key == res["object_key"]
        uploaded_obj = fake_s3.objects[("sync-global-bkt", f"eyeimgmgr/{res['object_key']}")]
        assert b"PATIENT_NAME_SENSITIVE_PII" not in uploaded_obj["body"]
        assert uploaded_obj["cache_control"] == "private, max-age=300"
        assert orig_path.exists()  # Local-first: never deleted!

        # 3. Overwrite / repull bumps generation to 2; uploading gen 2 supersedes gen 1 and enqueues delete of gen 1
        outbox_g2 = enqueue_sync(db_session, esi, "original", bump_generation=True, dispatch_after_commit=False)
        assert outbox_g2 is not None and outbox_g2.target_generation == 2
        res2 = execute_sync_upload(db_session, outbox_g2.id, s3_client=fake_s3)
        assert res2["status"] == "success"
        assert res2["object_key"].endswith("fundus_orig.g2.jpg")
        db_session.refresh(esi)
        assert esi.s3_object_key == res2["object_key"]

        del_outbox = (
            db_session.query(S3SyncStatus)
            .filter_by(file_type="encounter_set_image", file_id=esi.id, operation="delete", object_key=res["object_key"])
            .first()
        )
        assert del_outbox is not None and del_outbox.status == "pending"
        del_res = execute_sync_delete(db_session, del_outbox.id, s3_client=fake_s3)
        assert del_res["status"] == "success"
        assert ("sync-global-bkt", f"eyeimgmgr/{res['object_key']}") in fake_s3.deleted

        # 4. Generation race lost mid-upload -> immediately deletes unpublished object!
        outbox_g3 = enqueue_sync(db_session, esi, "original", bump_generation=True, dispatch_after_commit=False)
        assert outbox_g3 is not None and outbox_g3.target_generation == 3

        # Simulate concurrent repull bumping generation to 4 AFTER upload starts by wrapping put_object
        orig_put = fake_s3.put_object

        def _racy_put(**kwargs):
            r = orig_put(**kwargs)
            esi.s3_sync_generation = 4
            db_session.flush()
            return r

        fake_s3.put_object = _racy_put  # type: ignore[method-assign]
        res_race = execute_sync_upload(db_session, outbox_g3.id, s3_client=fake_s3)
        assert res_race["status"] == "skipped"
        assert res_race["reason"] == "generation_race_lost"
        # Unpublished .g3 key must have been deleted immediately
        assert any(k.endswith("fundus_orig.g3.jpg") for _, k in fake_s3.deleted)
        db_session.refresh(esi)
        assert esi.s3_object_key == res2["object_key"]  # Still points to valid .g2!

        # 5. Hard delete enqueues durable deletes for all synced keys
        del_rows = enqueue_delete_for_row(db_session, esi, dispatch_after_commit=False)
        assert len(del_rows) == 1
        assert del_rows[0].object_key == res2["object_key"]
    finally:
        import shutil

        shutil.rmtree(folder_abs, ignore_errors=True)


def test_inv5_inactive_project_binding_fails_closed_no_fallback(db_session, core_test_data, admin_user):
    lab_unit = db_session.merge(core_test_data["lab_unit"])
    hospital = db_session.merge(core_test_data["hospital"])

    # Active default global exists
    g_cfg = create_storage_config(
        db_session,
        actor_user_id=admin_user.id,
        scope="global",
        name=f"Inv5 Global {uuid4().hex[:6]}",
        provider="gcp",
        bucket_name="inv5-global-bkt",
        region="asia-south1",
        access_key="AK",
        secret_key="SK",
        set_default_global=True,
    )
    project = Project(title=f"Inv5 Proj {uuid4().hex[:6]}", code=f"I5{uuid4().hex[:6]}".upper())
    db_session.add(project)
    db_session.flush()

    p_cfg = create_storage_config(
        db_session,
        actor_user_id=admin_user.id,
        scope="project",
        project_id=project.id,
        name=f"Inv5 Proj Store {uuid4().hex[:6]}",
        provider="gcp",
        bucket_name="inv5-proj-bkt",
        region="asia-south1",
        access_key="AK",
        secret_key="SK",
    )
    set_project_storage_binding(db_session, project_id=project.id, s3_config_id=p_cfg.id, actor_user_id=admin_user.id)
    # Deactivate the explicitly bound project store
    toggle_config_active(db_session, p_cfg.id, is_active=False, actor_user_id=admin_user.id)

    enc = PatientEncounters(
        name="Inv5 Patient",
        patient_id=f"MRN-{uuid4().hex[:6]}",
        capture_date="2026-12-17",
        project_id=project.id,
        lab_unit_id=lab_unit.id,
    )
    db_session.add(enc)
    db_session.flush()

    esi = EncounterSetImage(
        uuid=str(uuid4()),
        patient_encounter_id=enc.id,
        spatial_position=1,
        original_filename="img.jpg",
        folder_rel="files/encounter_sets/nonexistent",
        project_id=project.id,
        hospital_id=hospital.id,
    )
    db_session.add(esi)
    db_session.flush()

    outbox = enqueue_sync(db_session, esi, "original", dispatch_after_commit=False)
    assert outbox is not None
    assert outbox.status == "failed"
    assert "inactive" in (outbox.last_error or "").lower()
    assert esi.s3_config_id is None  # NEVER fell back to g_cfg!
    assert g_cfg.id != outbox.s3_config_id


def test_split_pdf_backfill_dry_run_apply_and_sweeper(db_session, core_test_data, admin_user):
    lab_unit = db_session.merge(core_test_data["lab_unit"])
    create_storage_config(
        db_session,
        actor_user_id=admin_user.id,
        scope="global",
        name=f"Backfill Global {uuid4().hex[:6]}",
        provider="gcp",
        bucket_name="backfill-global-bkt",
        region="asia-south1",
        access_key="AK",
        secret_key="SK",
        set_default_global=True,
    )
    project = Project(title=f"BF Proj {uuid4().hex[:6]}", code=f"BF{uuid4().hex[:6]}".upper())
    db_session.add(project)
    db_session.flush()

    zf = ZipFile(
        zip_filename=f"bf_{uuid4().hex[:6]}.zip",
        md5_hash=uuid4().hex,
        upload_date=datetime(2026, 12, 17, tzinfo=timezone.utc).date(),
    )
    db_session.add(zf)
    db_session.flush()

    enc = PatientEncounters(
        name="BF Patient",
        patient_id=f"MRN-{uuid4().hex[:6]}",
        capture_date="2026-12-17",
        project_id=project.id,
        lab_unit_id=lab_unit.id,
        zip_file_id=zf.id,
    )
    db_session.add(enc)
    db_session.flush()

    pdf_dir = DR_PDF_DIR / "2026_12_17"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    pdf_name = f"_pytest_dr_{uuid4().hex[:8]}.pdf"
    pdf_path = pdf_dir / pdf_name
    pdf_path.write_bytes(b"%PDF-1.4\n%test split dr report\n")

    try:
        dr = DiabeticRetinopathyReport(
            patient_encounter_id=enc.id,
            result="Mild NPDR",
            report_file_name=pdf_name,
        )
        db_session.add(dr)
        db_session.flush()

        # Dry-run sees the unsynced split DR report
        dry = scan_or_enqueue_backfill(
            db_session,
            file_types=("dr_report",),
            project_id=project.id,
            apply=False,
        )
        assert dry[0].candidate_rows == 1
        assert dry[0].existing_files == 1
        assert dry[0].total_bytes == pdf_path.stat().st_size
        assert dry[0].enqueued_items == 0

        # Apply enqueues it once; second apply is idempotent (0 new items)
        applied = scan_or_enqueue_backfill(
            db_session,
            file_types=("dr_report",),
            project_id=project.id,
            apply=True,
            dispatch_after_commit=False,
        )
        assert applied[0].enqueued_items == 1
        applied2 = scan_or_enqueue_backfill(
            db_session,
            file_types=("dr_report",),
            project_id=project.id,
            apply=True,
            dispatch_after_commit=False,
        )
        assert applied2[0].enqueued_items == 0

        # Upload executes cleanly on split PDF
        outbox = db_session.query(S3SyncStatus).filter_by(file_type="dr_report", file_id=dr.id).one()
        fake_s3 = _FakeS3Store()
        res = execute_sync_upload(db_session, outbox.id, s3_client=fake_s3)
        assert res["status"] == "success"
        db_session.refresh(dr)
        assert dr.s3_object_key == res["object_key"]

        # Sweeper picks up retryable failed items and ignores exhausted items
        retryable = S3SyncStatus(
            file_type="dr_report", file_id=88001, variant="original", operation="upload", status="failed", attempt_count=2
        )
        exhausted = S3SyncStatus(
            file_type="dr_report", file_id=88002, variant="original", operation="upload", status="failed", attempt_count=5
        )
        db_session.add_all([retryable, exhausted])
        db_session.flush()
        swept = sweep_outbox_items(db_session, limit=50)
        swept_ids = {sid for _, sid in swept}
        assert retryable.id in swept_ids
        assert exhausted.id not in swept_ids
    finally:
        pdf_path.unlink(missing_ok=True)
