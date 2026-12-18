"""Integration tests for Phase 5: presigned 307 web/mobile delivery, ?source=local, INV-2/INV-3, and dynamic CSP."""
from __future__ import annotations

import base64
import io
import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from PIL import Image

from encounter_sets.models import EncounterSetAttachment
from models import (
    BASE_DIR,
    DR_PDF_DIR,
    DiabeticRetinopathyReport,
    EncounterSetImage,
    PatientEncounters,
    Project,
    ZipFile,
)
from object_storage.delivery import should_force_local_delivery, try_presigned_redirect
from object_storage.resolver import invalidate_origin_cache
from object_storage.service import archive_storage_config, create_storage_config
from tests.helpers.factories import UserFactory


@pytest.fixture(autouse=True)
def _master_key(monkeypatch):
    monkeypatch.setenv("S3_ENCRYPTION_KEY", base64.b64encode(os.urandom(32)).decode("ascii"))
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k1")
    invalidate_origin_cache()
    yield
    invalidate_origin_cache()


def _tiny_jpeg() -> bytes:
    img = Image.new("RGB", (16, 16), color=(10, 80, 120))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_web_presigned_307_source_local_inv2_inv3_and_dynamic_csp(app, db_session, core_test_data):
    admin = UserFactory.create_admin(db_session, username=f"admin_deliv_{uuid4().hex[:8]}")
    client = app.test_client(user=admin)
    lab_unit = db_session.merge(core_test_data["lab_unit"])
    hospital = db_session.merge(core_test_data["hospital"])

    g_cfg = create_storage_config(
        db_session,
        actor_user_id=admin.id,
        scope="global",
        name=f"Delivery GCS {uuid4().hex[:6]}",
        provider="gcp",
        bucket_name="deliv-gcs-bkt",
        region="asia-south1",
        access_key="GOOG1E_DELIV",
        secret_key="DELIV_SECRET",
        set_default_global=True,
    )
    archived_cfg = create_storage_config(
        db_session,
        actor_user_id=admin.id,
        scope="global",
        name=f"Archived GCS {uuid4().hex[:6]}",
        provider="gcp",
        bucket_name="archived-gcs-bkt",
        region="asia-south1",
        access_key="GOOG1E_ARCH",
        secret_key="ARCH_SECRET",
        set_default_global=False,
    )

    project = Project(title=f"Deliv Proj {uuid4().hex[:6]}", code=f"DP{uuid4().hex[:6]}".upper())
    db_session.add(project)
    db_session.flush()

    zf = ZipFile(
        zip_filename=f"deliv_{uuid4().hex[:6]}.zip",
        md5_hash=uuid4().hex,
        upload_date=datetime(2026, 12, 17, tzinfo=timezone.utc).date(),
    )
    db_session.add(zf)
    db_session.flush()

    enc = PatientEncounters(
        name="Delivery Patient",
        patient_id=f"MRN-{uuid4().hex[:6]}",
        capture_date="2026-12-17",
        project_id=project.id,
        lab_unit_id=lab_unit.id,
        zip_file_id=zf.id,
    )
    db_session.add(enc)
    db_session.flush()

    folder_rel = f"files/encounter_sets/_pytest_deliv_{uuid4().hex[:8]}"
    folder_abs = BASE_DIR / folder_rel
    folder_abs.mkdir(parents=True, exist_ok=True)
    orig_path = folder_abs / "orig.jpg"
    edited_path = folder_abs / "edited_orig.jpg"
    att_path = folder_abs / "report.pdf"
    orig_path.write_bytes(_tiny_jpeg())
    edited_path.write_bytes(_tiny_jpeg())
    att_path.write_bytes(b"%PDF-1.4\n%att\n")

    dr_dir = DR_PDF_DIR / "2026_12_17"
    dr_dir.mkdir(parents=True, exist_ok=True)
    dr_name = f"_pytest_deliv_dr_{uuid4().hex[:8]}.pdf"
    dr_path = dr_dir / dr_name
    dr_path.write_bytes(b"%PDF-1.4\n%dr\n")

    try:
        esi = EncounterSetImage(
            uuid=str(uuid4()),
            patient_encounter_id=enc.id,
            spatial_position=1,
            original_filename="orig.jpg",
            folder_rel=folder_rel,
            project_id=project.id,
            hospital_id=hospital.id,
            s3_config_id=g_cfg.id,
            s3_object_key=f"{folder_rel}/orig.g1.jpg",
        )
        att = EncounterSetAttachment(
            uuid=str(uuid4()),
            patient_encounter_id=enc.id,
            asset_kind="pdf",
            original_filename="report.pdf",
            stored_filename="report.pdf",
            folder_rel=folder_rel,
            mime_type="application/pdf",
            project_id=project.id,
            hospital_id=hospital.id,
            s3_config_id=archived_cfg.id,
            s3_object_key=f"{folder_rel}/report.g1.pdf",
        )
        dr = DiabeticRetinopathyReport(
            patient_encounter_id=enc.id,
            result="No DR",
            report_file_name=dr_name,
            s3_config_id=g_cfg.id,
            s3_object_key=f"files/dr_pdfs/2026_12_17/{dr_name}",
        )
        db_session.add_all([esi, att, dr])
        db_session.flush()

        # Archive archived_cfg (INV-3: keeps is_readable=True so historical attachment still redirects!)
        archive_storage_config(db_session, archived_cfg.id, actor_user_id=admin.id)

        # 1. Synced EncounterSetImage -> HTTP 307 presigned GCS URL + private, no-cache
        r_cloud = client.get(f"/media/encounter_set/img/{esi.uuid}")
        assert r_cloud.status_code == 307
        assert r_cloud.headers["Location"].startswith("https://storage.googleapis.com/deliv-gcs-bkt/eyeimgmgr/")
        assert r_cloud.headers["Cache-Control"] == "private, no-cache"
        assert r_cloud.headers["X-Media-Source"] == "cloud"

        # 2. Time-bucketed presign returns identical URL on repeat view within the window
        r_cloud2 = client.get(f"/media/encounter_set/img/{esi.uuid}")
        assert r_cloud2.status_code == 307
        assert r_cloud2.headers["Location"] == r_cloud.headers["Location"]

        # 3. ?source=local bypasses 307 and serves local image bytes (for edit_image.js canvas)
        r_local = client.get(f"/media/encounter_set/img/{esi.uuid}?source=local")
        assert r_local.status_code == 200
        assert r_local.mimetype == "image/jpeg"

        # 3b. X-Media-Delivery: url returns JSON presigned URL for Grader PWA SW,
        # while ?source=local still forces local bytes even with X-Media-Delivery: url.
        r_url = client.get(
            f"/media/encounter_set/img/{esi.uuid}",
            headers={"X-Media-Delivery": "url"},
        )
        assert r_url.status_code == 200
        assert r_url.mimetype == "application/json"
        url_payload = r_url.get_json()
        assert url_payload["url"].startswith("https://storage.googleapis.com/deliv-gcs-bkt/eyeimgmgr/")
        assert r_url.headers["X-Media-Delivery"] == "url"
        assert r_url.headers["X-Media-Source"] == "cloud"
        assert r_url.headers["Cache-Control"] == "private, no-store"
        assert "X-Media-Delivery" in r_url.headers.get("Vary", "")

        r_local_url_hdr = client.get(
            f"/media/encounter_set/img/{esi.uuid}?source=local",
            headers={"X-Media-Delivery": "url"},
        )
        assert r_local_url_hdr.status_code == 200
        assert r_local_url_hdr.mimetype == "image/jpeg"

        # 4. INV-2: Once edited_filename is set locally without s3_object_key_edited, NEVER redirect to unedited cloud key!
        esi.edited_filename = "edited_orig.jpg"
        esi.s3_object_key_edited = None
        db_session.flush()
        r_inv2 = client.get(f"/media/encounter_set/img/{esi.uuid}")
        assert r_inv2.status_code == 200  # Served local edited bytes, NOT 307 to orig.g1.jpg!
        r_inv2_url = client.get(
            f"/media/encounter_set/img/{esi.uuid}",
            headers={"X-Media-Delivery": "url"},
        )
        assert r_inv2_url.status_code == 200
        assert r_inv2_url.mimetype == "image/jpeg"

        # Once edited key syncs, redirects to edited key!
        esi.s3_object_key_edited = f"{folder_rel}/edited_orig.g2.jpg"
        db_session.flush()
        r_edited = client.get(f"/media/encounter_set/img/{esi.uuid}")
        assert r_edited.status_code == 307
        assert "edited_orig.g2.jpg" in r_edited.headers["Location"]

        # 5. Split DR PDF redirects with inline PDF response headers
        r_dr = client.get(f"/reports/dr/by-uuid/{dr.uuid}")
        assert r_dr.status_code == 307
        assert "response-content-type=application%2Fpdf" in r_dr.headers["Location"]
        assert "response-content-disposition=inline" in r_dr.headers["Location"]

        # 6. INV-3: EncounterSetAttachment on archived (readable) config still returns 307!
        r_att = client.get(f"/uploads/encountersets/attachments/{att.uuid}")
        assert r_att.status_code == 307
        assert "archived-gcs-bkt" in r_att.headers["Location"]

        # 7. Dynamic CSP header on HTML pages includes https://storage.googleapis.com in frame-src & connect-src
        invalidate_origin_cache()
        r_html = client.get("/admin/s3-configs")
        assert r_html.status_code == 200
        csp = r_html.headers.get("Content-Security-Policy", "")
        assert "frame-src 'self' https://storage.googleapis.com" in csp
        assert "https://storage.googleapis.com" in csp.split("connect-src")[1].split(";")[0]

        # 7b. Flutter Mobile PWA (/mobile/) also receives dynamic CSP with storage origin in connect-src
        from pathlib import Path

        mobile_index = Path(app.root_path) / "static" / "mobile-pwa" / "index.html"
        if mobile_index.is_file():
            r_mobile_pwa = client.get("/mobile/")
            assert r_mobile_pwa.status_code == 200
            mob_csp = r_mobile_pwa.headers.get("Content-Security-Policy", "")
            assert "https://storage.googleapis.com" in mob_csp.split("connect-src")[1].split(";")[0]

        # 8. Mobile opt-in header gating (default raw bytes vs X-Media-Delivery: redirect/url)
        with app.test_request_context("/api/mobile/v1/field/encounters/x/report"):
            assert should_force_local_delivery(mobile_opt_in=True) is True
            assert try_presigned_redirect(db_session, att, mobile_opt_in=True) is None
        with app.test_request_context(
            "/api/mobile/v1/field/encounters/x/report",
            headers={"X-Media-Delivery": "redirect"},
        ):
            assert should_force_local_delivery(mobile_opt_in=True) is False
            mob_resp = try_presigned_redirect(db_session, att, mobile_opt_in=True)
            assert mob_resp is not None and mob_resp.status_code == 307
            assert "X-Media-Delivery" in mob_resp.headers.get("Vary", "")
        with app.test_request_context(
            "/api/mobile/v1/field/encounters/x/report",
            headers={"X-Media-Delivery": "url"},
        ):
            assert should_force_local_delivery(mobile_opt_in=True) is False
            mob_url_resp = try_presigned_redirect(db_session, att, mobile_opt_in=True)
            assert mob_url_resp is not None and mob_url_resp.status_code == 200
            assert mob_url_resp.headers["X-Media-Delivery"] == "url"
            assert "archived-gcs-bkt" in mob_url_resp.get_json()["url"]
        with app.test_request_context(
            f"/api/mobile/v1/field/encounters/{enc.uuid}/images/{esi.uuid}",
            headers={"X-Media-Delivery": "url"},
        ):
            force_local = should_force_local_delivery(mobile_opt_in=True)
            assert force_local is False
            esi_url_resp = try_presigned_redirect(
                db_session, esi, variant="original", force_local=force_local
            )
            assert esi_url_resp is not None and esi_url_resp.status_code == 200
            assert esi_url_resp.headers["X-Media-Delivery"] == "url"
            assert "edited_orig.g2.jpg" in esi_url_resp.get_json()["url"]
        with app.test_request_context(
            f"/api/mobile/v1/field/encounters/{enc.uuid}/images/{esi.uuid}?source=local",
            headers={"X-Media-Delivery": "url"},
        ):
            assert should_force_local_delivery(mobile_opt_in=True) is True
    finally:
        import shutil

        shutil.rmtree(folder_abs, ignore_errors=True)
        dr_path.unlink(missing_ok=True)
