import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

from PIL import Image

from encounter_set_types.models import EncounterSetType
from iitk_api_integration.contracts import IITKImageDTO, IITKImageInventory, IITKSessionDTO
from iitk_api_integration.models import IITKApiProjectConfig, IITKApiSessionLink
from iitk_api_integration.service import (
    RuntimeConfig,
    _persist_session,
    _sync_session,
    project_connection_context,
    recover_stale_config_syncs,
    remap_iitk_encounter_site,
    reclaim_stale_sync_locks,
    save_project_connection,
    site_mapping_catalog,
)
from models import CeleryBeatSchedule, EncounterSetImage, Hospital, LabUnit, PatientEncounters, Project, SensitiveOperationAudit
from upload_profiles.models import ProjectUploadProfile, UploadProfile, UploadProfileEncounterSetType
from utils.encryption import decrypt_password_with_salt
from tests.conftest import create_authenticated_client


def jpeg(color="blue") -> bytes:
    output = BytesIO()
    Image.new("RGB", (20, 12), color=color).save(output, format="JPEG")
    return output.getvalue()


def source(status: str, image_count: int, positions: tuple[str, ...], *, site: str = "delhi") -> IITKSessionDTO:
    return IITKSessionDTO("session-1", site, "closeup", "2026-08-01T01:30:00Z", positions, 9, status,
        image_count, "MRN-1", 42, "ou", "female", "other", "locally private", None)


def inventory(*positions: str) -> IITKImageInventory:
    return IITKImageInventory("session-1", "closeup", tuple(
        IITKImageDTO(f"private-{position}.jpg", position, len(jpeg(position == "primary" and "blue" or "green")), "image/jpeg", f"2026-08-01T01:3{index}:00Z")
        for index, position in enumerate(positions)
    ))


def setup_config(db_session, core_test_data):
    project = Project(title=f"IITK {uuid4()}", code=f"IITK{uuid4().hex[:8]}", active=True)
    profile = UploadProfile(name=f"IITK {uuid4()}", active=True)
    encounter_type = EncounterSetType(name=f"IITK {uuid4()}", code=f"iitk_{uuid4().hex[:8]}", active=True, metadata_schema_json={"fields": []}, asset_rules_json={})
    db_session.add_all([project, profile, encounter_type])
    db_session.flush()
    project_profile = ProjectUploadProfile(project_id=project.id, upload_profile_id=profile.id, active=True)
    db_session.add(project_profile)
    db_session.flush()
    db_session.add(UploadProfileEncounterSetType(upload_profile_id=profile.id, encounter_set_type_id=encounter_type.id, active=True))
    config = IITKApiProjectConfig(project_id=project.id, lab_unit_id=core_test_data["lab_unit"].id,
        project_upload_profile_id=project_profile.id, encounter_set_type_id=encounter_type.id,
        base_url="https://iitk.test", api_token_encrypted="unused", secret_salt="a" * 64, active=True)
    db_session.add(config)
    db_session.flush()
    runtime = RuntimeConfig(config.id, project.id, core_test_data["lab_unit"].id, profile.id, encounter_type.id,
        None, core_test_data["hospital"].id, "https://iitk.test", "secret", None, None, None)
    return runtime


def destination(db_session, hospital_name: str, lab_unit_name: str):
    hospital = db_session.query(Hospital).filter_by(name=hospital_name).one_or_none()
    if hospital is None:
        hospital = Hospital(name=hospital_name)
        db_session.add(hospital)
        db_session.flush()
    lab_unit = db_session.query(LabUnit).filter_by(hospital_id=hospital.id, name=lab_unit_name).one_or_none()
    if lab_unit is None:
        lab_unit = LabUnit(hospital_id=hospital.id, name=lab_unit_name)
        db_session.add(lab_unit)
        db_session.flush()
    return hospital, lab_unit


def test_partial_session_is_created_then_updated_in_place(db_session, core_test_data, admin_user, app, monkeypatch, tmp_path):
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    monkeypatch.setattr("iitk_api_integration.service.generate_thumbnail", lambda *args: False)

    first_inventory = inventory("primary")
    first = _persist_session(runtime, source("partial", 2, ("primary", "consent")), first_inventory, {"primary": jpeg()})
    second_inventory = inventory("primary", "up")
    second = _persist_session(runtime, source("complete", 3, ("primary", "up", "consent")), second_inventory, {"up": jpeg("green")})

    link = db_session.query(IITKApiSessionLink).one()
    encounter = db_session.get(PatientEncounters, link.patient_encounter_id)
    images = db_session.query(EncounterSetImage).filter_by(patient_encounter_id=encounter.id).order_by(EncounterSetImage.spatial_position).all()
    assert first["encounters_created"] == 1
    assert second["encounters_updated"] == 1
    assert db_session.query(PatientEncounters).filter_by(project_id=runtime.project_id).count() == 1
    assert link.source_status == "complete"
    assert [image.spatial_position for image in images] == [1, 3]
    assert all(image.creates_task is True for image in images)
    assert encounter.metadata_json["patient"]["hospital_UHID"] == "MRN-1"
    assert encounter.metadata_json["encounter"]["capture_status"] == "complete"
    assert encounter.metadata_json["upload"]["source_kind"] == "iitk_api"
    assert all((tmp_path / image.folder_rel / image.original_filename).exists() for image in images)
    assert [image.metadata_json["source_filename"] for image in images] == ["private-primary.jpg", "private-up.jpg"]
    assert all(image.original_filename != image.metadata_json["source_filename"] for image in images)

    corrected = replace(source("complete", 3, ("primary", "up")), mrn="MRN-2")
    unchanged_inventory = link.source_metadata_json["upstream_image_inventory_payload"]
    encounter.encounter_verified_status = "verified"
    db_session.flush()

    _persist_session(runtime, corrected, second_inventory, {}, update_metadata=False, existing_only=True)
    assert encounter.patient_id == "MRN-1"
    changed = _persist_session(runtime, corrected, None, {}, existing_only=True)
    repeated = _persist_session(runtime, corrected, None, {}, existing_only=True)
    assert changed["metadata_record_id_updated"] == encounter.id
    assert "metadata_record_id_updated" not in repeated
    assert encounter.patient_id == "MRN-2"
    assert encounter.metadata_json["patient"]["hospital_UHID"] == "MRN-2"
    assert encounter.encounter_verified_status == "verified"
    assert link.source_metadata_json["upstream_image_inventory_payload"] == unchanged_inventory
    assert db_session.query(EncounterSetImage.id).order_by(EncounterSetImage.id).all() == [(image.id,) for image in images]
    audit = db_session.query(SensitiveOperationAudit).filter_by(operation_type="iitk_mrn_correction").one()
    client = create_authenticated_client(app, admin_user, db_session)
    detail = client.get(f"/admin/sensitive-operations/{audit.id}")
    assert detail.status_code == 200
    assert "no-store" in detail.headers["Cache-Control"]
    assert detail.get_json()["result_details"] == {
        "patient_encounter_id": encounter.id,
        "old_mrn": "MRN-1",
        "new_mrn": "MRN-2",
        "old_json_uhid": "MRN-1",
    }


def test_browser_source_sync_reports_iitk_metadata_progress(db_session, core_test_data, admin_user, app, monkeypatch, tmp_path):
    from encounter_sets import source_sync
    from iitk_api_integration import service

    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr(service, "BASE_DIR", tmp_path)
    monkeypatch.setattr(service, "_runtime_from_row", lambda config: runtime)
    _persist_session(runtime, source("partial", 0, ()), inventory(), {})
    original = db_session.query(PatientEncounters).filter_by(project_id=runtime.project_id).one()

    corrected = replace(source("partial", 0, ()), mrn="MRN-2")
    unlinked = replace(corrected, session_id="unlinked-session", mrn="UNLINKED")

    class MetadataClient:
        def __init__(self, token, *, base_url):
            pass

        def list_sessions(self, **kwargs):
            assert kwargs["from_date"] == kwargs["to_date"] == "2026-08-01"
            return SimpleNamespace(sessions=[corrected, unlinked], next_page_token=None)

    monkeypatch.setattr(service, "IITKClient", MetadataClient)
    monkeypatch.setattr(source_sync, "dispatch", lambda jobs, *, user_id: None)
    client = create_authenticated_client(app, admin_user, db_session)
    response = client.post(f"/api/encounter-sets/projects/{runtime.project_id}/source-sync", json={
        "start_date": "2026-08-01", "end_date": "2026-08-01", "mode": "update_existing_metadata",
    })
    assert response.status_code == 202
    result = response.get_json()["data"]
    assert client.get(result["progress_url"]).get_json()["data"]["jobs"][0]["status"] == "queued"

    assert source_sync.run_iitk_job(result["job_ids"]["iitk"], user_id=admin_user.id)["status"] == "completed"
    progress = client.get(result["progress_url"]).get_json()["data"]["jobs"]
    assert progress == [{
        "source": "IIT-K", "status": "completed", "finished": 1, "total": 1,
        "failed": 0, "metadata_records_updated": 1, "error": None,
    }]
    db_session.refresh(original)
    assert original.patient_id == "MRN-2"
    assert db_session.query(PatientEncounters).filter_by(project_id=runtime.project_id).count() == 1


def test_inventory_sync_backfills_exact_source_filename_without_redownload(
    db_session, core_test_data, app, monkeypatch, tmp_path
):
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    monkeypatch.setattr("iitk_api_integration.service.generate_thumbnail", lambda *args: False)
    current_inventory = inventory("primary")
    _persist_session(runtime, source("partial", 1, ("primary",)), current_inventory, {"primary": jpeg()})
    image = db_session.query(EncounterSetImage).one()
    local_filename = image.original_filename
    metadata = dict(image.metadata_json)
    metadata.pop("source_filename")
    image.metadata_json = metadata
    db_session.flush()

    result = _persist_session(runtime, source("partial", 1, ("primary",)), current_inventory, {})
    db_session.refresh(image)

    assert result["images_unchanged"] == 1
    assert image.original_filename == local_filename
    assert image.metadata_json["source_filename"] == "private-primary.jpg"


def test_inventory_sync_repairs_legacy_image_task_eligibility(
    db_session, core_test_data, app, monkeypatch, tmp_path
):
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    monkeypatch.setattr("iitk_api_integration.service.generate_thumbnail", lambda *args: False)
    current_inventory = inventory("primary")
    _persist_session(runtime, source("partial", 1, ("primary",)), current_inventory, {"primary": jpeg()})
    image = db_session.query(EncounterSetImage).one()
    image.creates_task = False
    db_session.flush()

    _persist_session(runtime, source("partial", 1, ("primary",)), current_inventory, {})
    db_session.refresh(image)

    assert image.creates_task is True


def test_nine_position_reconciliation_retires_composite_and_normalizes_names(
    db_session, core_test_data, app, monkeypatch, tmp_path
):
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    monkeypatch.setattr("iitk_api_integration.service.generate_thumbnail", lambda *args: False)
    positions = ("primary", "up_left", "up", "up_right", "right", "down_right", "down", "down_left", "left")
    current_inventory = inventory(*positions)
    _persist_session(
        runtime,
        source("complete", 9, positions),
        current_inventory,
        {position: jpeg() for position in positions},
    )
    encounter = db_session.query(PatientEncounters).filter_by(project_id=runtime.project_id).one()
    composite_path = tmp_path / "files" / "encounter_sets" / "legacy" / str(encounter.id)
    composite_path.mkdir(parents=True)
    (composite_path / "legacy-composite.jpg").write_bytes(jpeg())
    composite = EncounterSetImage(
        uuid=str(uuid4()), patient_encounter_id=encounter.id, spatial_position=10,
        original_filename="legacy-composite.jpg",
        folder_rel=str(composite_path.relative_to(tmp_path)), asset_kind="clinical_image",
        creates_task=True, visible_to_grader=True, is_pii=False,
        project_id=runtime.project_id, hospital_id=runtime.hospital_id,
        metadata_json={"source_kind": "iitk_api", "gaze_position": "composite", "source_present": True},
    )
    db_session.add(composite)
    db_session.flush()

    corrected_inventory = IITKImageInventory(
        current_inventory.session_id,
        current_inventory.mode,
        tuple(
            replace(item, filename=f"corrected-{item.position}.jpg")
            for item in current_inventory.images
        ),
    )
    _persist_session(runtime, source("complete", 9, positions), corrected_inventory, {})
    db_session.refresh(encounter)
    db_session.refresh(composite)
    active_images = db_session.query(EncounterSetImage).filter_by(
        patient_encounter_id=encounter.id, visible_to_grader=True, creates_task=True,
    ).order_by(EncounterSetImage.spatial_position).all()

    assert encounter.metadata_json["encounter"]["captured_positions"] == list(positions)
    assert [image.spatial_position for image in active_images] == list(range(1, 10))
    assert [image.original_filename for image in active_images] == [f"{position}.jpg" for position in positions]
    assert [image.metadata_json["source_filename"] for image in active_images] == [
        f"corrected-{position}.jpg" for position in positions
    ]
    assert composite.metadata_json["source_present"] is False
    assert composite.creates_task is False
    assert composite.visible_to_grader is False


def test_complete_upstream_session_and_inventory_payloads_are_preserved_for_audit(
    db_session, core_test_data, app, monkeypatch, tmp_path
):
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    monkeypatch.setattr("iitk_api_integration.service.generate_thumbnail", lambda *args: False)
    raw_session = {
        "sessionId": "session-1",
        "mrn": "MRN-1",
        "futureSessionField": {"nested": [1, "kept"]},
    }
    raw_image = {
        "filename": "private-primary.jpg",
        "position": "primary",
        "contentType": "image/jpeg",
        "futureImageField": {"kept": True},
    }
    raw_inventory = {
        "sessionId": "session-1",
        "mode": "closeup",
        "images": [raw_image],
        "futureInventoryField": ["also", "kept"],
    }
    source_dto = replace(source("partial", 1, ("primary",)), raw_payload=raw_session)
    parsed_inventory = inventory("primary")
    image_dto = replace(parsed_inventory.images[0], raw_payload=raw_image)
    inventory_dto = IITKImageInventory(
        parsed_inventory.session_id,
        parsed_inventory.mode,
        (image_dto,),
        raw_payload=raw_inventory,
    )

    _persist_session(runtime, source_dto, inventory_dto, {"primary": jpeg()})

    link = db_session.query(IITKApiSessionLink).one()
    image = db_session.query(EncounterSetImage).one()
    assert link.source_metadata_json["upstream_session_payload"] == raw_session
    assert link.source_metadata_json["upstream_image_inventory_payload"] == raw_inventory
    assert image.metadata_json["upstream_payload"] == raw_image


def test_capture_datetime_is_normalized_and_dated_in_utc(db_session, core_test_data, app, monkeypatch, tmp_path):
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    source_with_offset = replace(source("partial", 0, ()), started_at="2026-08-01T00:30:00+05:30")

    _persist_session(runtime, source_with_offset, inventory(), {})

    encounter = db_session.query(PatientEncounters).filter_by(project_id=runtime.project_id).one()
    assert encounter.capture_date == "2026-07-31"
    assert encounter.capture_date_dt.isoformat() == "2026-07-31"
    assert encounter.metadata_json["encounter"]["capture_datetime"] == "2026-07-31T19:00:00Z"


def test_site_mapping_routes_import_and_preserves_editable_site(
    db_session, core_test_data, app, monkeypatch, tmp_path, caplog
):
    rpc, delhi_lab = destination(db_session, "RPC AIIMS", "Deepsekhar Das")
    kalyani, kalyani_lab = destination(db_session, "AIIMS Kalyani", "Ophthalmology")
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    monkeypatch.setattr("iitk_api_integration.service.generate_thumbnail", lambda *args: False)

    _persist_session(runtime, source("partial", 1, ("primary",)), inventory("primary"), {"primary": jpeg()})
    link = db_session.query(IITKApiSessionLink).one()
    encounter = db_session.get(PatientEncounters, link.patient_encounter_id)
    image = db_session.query(EncounterSetImage).filter_by(patient_encounter_id=encounter.id).one()

    assert encounter.lab_unit_id == delhi_lab.id
    assert image.hospital_id == rpc.id
    assert encounter.metadata_json["patient"]["site_recruitment"] == "delhi"
    assert encounter.metadata_json["upload"]["source_site"] == "delhi"
    assert encounter.metadata_json["upload"]["site_mapping_status"] == "mapped"

    metadata = dict(encounter.metadata_json)
    metadata["patient"] = {**metadata["patient"], "site_recruitment": "kalyani"}
    encounter.metadata_json = metadata
    caplog.set_level(logging.INFO, logger="iitk_api_integration.service")
    remap_iitk_encounter_site(db_session, encounter)
    db_session.flush()

    custody_log = next(
        record for record in caplog.records
        if record.message.startswith("IITK verification custody remap")
    )
    assert f"encounter_id={encounter.id}" in custody_log.message
    assert f"old_lab_unit_id={delhi_lab.id}" in custody_log.message
    assert f"new_lab_unit_id={kalyani_lab.id}" in custody_log.message
    assert f"new_hospital_id={kalyani.id}" in custody_log.message

    _persist_session(runtime, source("partial", 1, ("primary",), site="delhi"), inventory("primary"), {})
    db_session.refresh(encounter)
    db_session.refresh(image)

    assert encounter.lab_unit_id == kalyani_lab.id
    assert image.hospital_id == kalyani.id
    assert encounter.metadata_json["patient"]["site_recruitment"] == "kalyani"
    assert encounter.metadata_json["upload"]["source_site"] == "delhi"


def test_unknown_site_imports_to_default_intake_lab(db_session, core_test_data, app, monkeypatch, tmp_path):
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)

    _persist_session(runtime, source("partial", 0, (), site="new-site"), inventory(), {})
    link = db_session.query(IITKApiSessionLink).one()
    encounter = db_session.get(PatientEncounters, link.patient_encounter_id)

    assert encounter.lab_unit_id == runtime.lab_unit_id
    assert encounter.metadata_json["patient"]["site_recruitment"] == "new-site"
    assert encounter.metadata_json["upload"]["source_site"] == "new-site"
    assert encounter.metadata_json["upload"]["site_mapping_status"] == "unmapped"


def test_site_mapping_catalog_uses_stable_names_not_database_ids():
    assert site_mapping_catalog() == {
        "bilaspur": {"hospital": "AIIMS Bilaspur", "lab_unit": "Ophthalmology"},
        "delhi": {"hospital": "RPC AIIMS", "lab_unit": "Deepsekhar Das"},
        "kalyani": {"hospital": "AIIMS Kalyani", "lab_unit": "Ophthalmology"},
        "nagpur": {"hospital": "AIIMS Nagpur", "lab_unit": "Ophthalmology"},
    }


def test_project_connection_saves_only_flag_and_encrypted_token_from_existing_target(
    db_session, core_test_data, app, monkeypatch
):
    _, default_lab = destination(db_session, "RPC AIIMS", "Deepsekhar Das")
    project = Project(title=f"IITK {uuid4()}", code=f"IITK{uuid4().hex[:8]}", active=True)
    profile = UploadProfile(name=f"IITK API {uuid4()}", active=True)
    encounter_type = EncounterSetType(
        name=f"IITK {uuid4()}", code=f"iitk_{uuid4().hex[:8]}", active=True,
        metadata_schema_json={"fields": []}, asset_rules_json={},
    )
    db_session.add_all([project, profile, encounter_type])
    db_session.flush()
    project_profile = ProjectUploadProfile(project_id=project.id, upload_profile_id=profile.id, active=True)
    db_session.add(project_profile)
    db_session.flush()
    db_session.add(UploadProfileEncounterSetType(
        upload_profile_id=profile.id, encounter_set_type_id=encounter_type.id, active=True,
    ))
    db_session.flush()
    monkeypatch.setattr("iitk_api_integration.service.manager_lab_unit_ids", lambda _user_id: {default_lab.id})

    row = save_project_connection(
        db_session, project.id, {"active": "true", "api_token": "private-token"}, manager_user_id=7,
    )
    encrypted_token = row.api_token_encrypted

    assert row.active is True
    assert row.lab_unit_id == default_lab.id
    assert row.project_upload_profile_id == project_profile.id
    assert row.encounter_set_type_id == encounter_type.id
    assert decrypt_password_with_salt(row.api_token_encrypted, row.secret_salt) == "private-token"

    save_project_connection(
        db_session, project.id, {"active": "true", "api_token": ""}, manager_user_id=7,
    )
    assert row.api_token_encrypted == encrypted_token

    save_project_connection(db_session, project.id, {"active": "false"}, manager_user_id=7)
    assert row.active is False


def test_disabled_non_iitk_project_does_not_show_iitk_target_warning(db_session):
    project = Project(
        title=f"Ordinary project {uuid4()}", code=f"ORD{uuid4().hex[:8]}", active=True,
    )
    first_profile = UploadProfile(name=f"First {uuid4()}", active=True)
    second_profile = UploadProfile(name=f"Second {uuid4()}", active=True)
    first_type = EncounterSetType(
        name=f"First type {uuid4()}", code=f"first_{uuid4().hex[:8]}", active=True,
        metadata_schema_json={"fields": []}, asset_rules_json={},
    )
    second_type = EncounterSetType(
        name=f"Second type {uuid4()}", code=f"second_{uuid4().hex[:8]}", active=True,
        metadata_schema_json={"fields": []}, asset_rules_json={},
    )
    db_session.add_all([project, first_profile, second_profile, first_type, second_type])
    db_session.flush()
    db_session.add_all([
        ProjectUploadProfile(project_id=project.id, upload_profile_id=first_profile.id, active=True),
        ProjectUploadProfile(project_id=project.id, upload_profile_id=second_profile.id, active=True),
        UploadProfileEncounterSetType(
            upload_profile_id=first_profile.id, encounter_set_type_id=first_type.id, active=True,
        ),
        UploadProfileEncounterSetType(
            upload_profile_id=second_profile.id, encounter_set_type_id=second_type.id, active=True,
        ),
    ])
    db_session.flush()

    context = project_connection_context(db_session, project.id)

    assert context["iitk_project_config"]["active"] is False
    assert context["iitk_project_target"] is None
    assert context["iitk_project_readiness_error"] is None


def test_iitk_minutely_schedule_is_seeded(db_session):
    row = db_session.query(CeleryBeatSchedule).filter_by(name="iitk-api-prospective-sync-minutely").one()
    assert row.queue == "screening_intake"
    assert row.crontab_minute == "*"
    assert row.crontab_hour == "*"
    assert row.task_name == "celery_tasks.tasks.iitk_tasks.queue_active_iitk_syncs_task"


def test_iitk_windowed_audit_preserves_incremental_cursor(db_session, core_test_data, app, monkeypatch):
    from iitk_api_integration import service

    runtime = setup_config(db_session, core_test_data)
    config = db_session.get(IITKApiProjectConfig, runtime.id)
    previous_sync = datetime(2026, 7, 1, tzinfo=timezone.utc)
    config.last_success_at = previous_sync
    db_session.flush()
    monkeypatch.setattr(service, "_runtime_from_row", lambda row: runtime)
    monkeypatch.setattr(service, "IITKClient", lambda *args, **kwargs: object())
    monkeypatch.setattr(service, "_collect_sessions", lambda *args, **kwargs: {})

    service.sync_config(runtime.id, since_date=datetime(2026, 8, 1, tzinfo=timezone.utc).date())
    db_session.refresh(config)
    assert config.last_success_at == previous_sync
    assert config.sync_started_at is None

    service.sync_config(runtime.id)
    db_session.refresh(config)
    assert config.last_success_at > previous_sync


def test_iitk_stale_recovery_schedule_is_seeded(db_session):
    row = db_session.query(CeleryBeatSchedule).filter_by(name="IITK API Stale Sync Recovery").one()
    assert row.queue == "maintenance"
    assert row.schedule_type == "interval"
    assert row.interval_seconds == 300
    assert row.task_name == "celery_tasks.tasks.iitk_tasks.recover_stale_iitk_syncs_task"


def test_only_stale_iitk_heartbeat_locks_are_reclaimed(db_session, core_test_data, app):
    stale_runtime = setup_config(db_session, core_test_data)
    recent_runtime = setup_config(db_session, core_test_data)
    now = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
    stale = db_session.get(IITKApiProjectConfig, stale_runtime.id)
    recent = db_session.get(IITKApiProjectConfig, recent_runtime.id)
    stale.sync_started_at = now - timedelta(minutes=16)
    recent.sync_started_at = now - timedelta(minutes=14)
    db_session.flush()

    reclaimed = reclaim_stale_sync_locks(now=now)

    assert reclaimed == [stale.id]
    assert stale.sync_started_at is None
    assert recent.sync_started_at == now - timedelta(minutes=14)


def test_stale_recovery_leaves_queueing_to_minutely_poll(
    db_session, core_test_data, app, monkeypatch
):
    runtime = setup_config(db_session, core_test_data)
    now = datetime(2026, 8, 1, 13, 0, tzinfo=timezone.utc)  # 18:30 IST
    config = db_session.get(IITKApiProjectConfig, runtime.id)
    config.sync_started_at = now - timedelta(minutes=16)
    db_session.flush()
    queued_ids = []
    monkeypatch.setattr(
        "iitk_api_integration.service._queue_config_ids",
        lambda config_ids: queued_ids.extend(config_ids) or [],
    )

    result = recover_stale_config_syncs(now=now)

    assert result["reclaimed_config_ids"] == [runtime.id]
    assert result["deferred_count"] == 1
    assert queued_ids == []


def test_session_commit_refreshes_active_sync_heartbeat(db_session, core_test_data, app, monkeypatch, tmp_path):
    runtime = setup_config(db_session, core_test_data)
    config = db_session.get(IITKApiProjectConfig, runtime.id)
    old_heartbeat = datetime(2026, 8, 1, 1, 0, tzinfo=timezone.utc)
    config.sync_started_at = old_heartbeat
    db_session.flush()
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)

    _persist_session(runtime, source("partial", 0, ()), inventory(), {})

    assert config.sync_started_at > old_heartbeat


def test_image_failure_still_imports_partial_session_metadata(db_session, core_test_data, app, monkeypatch, tmp_path):
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)

    class FailingClient:
        def list_images(self, session_id):
            assert session_id == "session-1"
            return inventory("primary")

        def get_image(self, session_id, filename):
            raise RuntimeError("private remote failure")

    result = _sync_session(FailingClient(), runtime, source("partial", 1, ("primary", "consent")))

    link = db_session.query(IITKApiSessionLink).one()
    encounter = db_session.get(PatientEncounters, link.patient_encounter_id)
    assert result["images_failed"] == 1
    assert encounter.metadata_json["encounter"]["capture_status"] == "partial"
    assert link.local_image_count == 0
    assert "private remote failure" in link.last_error


def test_sync_ignores_auxiliary_inventory_images_but_preserves_raw_audit_payload(
    db_session, core_test_data, app, monkeypatch, tmp_path
):
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    monkeypatch.setattr("iitk_api_integration.service.generate_thumbnail", lambda *args: False)
    gaze = inventory("primary")
    composite = replace(gaze.images[0], filename="composite.jpg", position="composite")
    raw_payload = {
        "sessionId": "session-1",
        "images": [
            {"filename": "private-primary.jpg", "position": "primary", "contentType": "image/jpeg"},
            {"filename": "composite.jpg", "position": "composite", "contentType": "image/jpeg"},
        ],
    }
    mixed_inventory = IITKImageInventory(
        gaze.session_id, gaze.mode, (gaze.images[0], composite), raw_payload=raw_payload,
    )

    class MixedClient:
        def list_images(self, session_id):
            assert session_id == "session-1"
            return mixed_inventory

        def get_image(self, session_id, filename):
            assert filename == "private-primary.jpg"
            return jpeg()

    result = _sync_session(MixedClient(), runtime, source("complete", 9, ("primary",)))

    link = db_session.query(IITKApiSessionLink).one()
    images = db_session.query(EncounterSetImage).all()
    assert result["images_created"] == 1
    assert [image.metadata_json["gaze_position"] for image in images] == ["primary"]
    assert link.source_metadata_json["upstream_image_inventory_payload"] == raw_payload


def test_downloaded_images_are_queued_for_metadata_and_pii_processing(
    db_session, core_test_data, app, monkeypatch, tmp_path
):
    """IITK images used to be written to disk and never scanned.

    Thumbnails and EXIF stripping happen inline here, but metadata extraction
    and burned-in-PII detection run through Celery afterwards - the Remidio path
    has always queued them, and this one did not.
    """
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    monkeypatch.setattr("iitk_api_integration.service.generate_thumbnail", lambda *args: False)

    queued: list[int] = []
    monkeypatch.setattr(
        "iitk_api_integration.service.queue_image_post_processing",
        lambda image_ids, **kwargs: queued.extend(image_ids) or len(list(image_ids)),
    )

    result = _persist_session(
        runtime, source("partial", 2, ("primary", "up")), inventory("primary", "up"),
        {"primary": jpeg(), "up": jpeg("green")},
    )

    images = db_session.query(EncounterSetImage).all()
    assert len(images) == 2
    assert sorted(queued) == sorted(image.id for image in images)
    assert result["images_post_processing_queued"] == 2


def test_images_without_new_bytes_are_not_requeued(
    db_session, core_test_data, app, monkeypatch, tmp_path
):
    """A re-sync that downloads nothing must not re-scan unchanged images."""
    runtime = setup_config(db_session, core_test_data)
    monkeypatch.setattr("iitk_api_integration.service.BASE_DIR", tmp_path)
    monkeypatch.setattr("iitk_api_integration.service.generate_thumbnail", lambda *args: False)
    _persist_session(runtime, source("partial", 1, ("primary",)), inventory("primary"), {"primary": jpeg()})

    queued: list[int] = []
    monkeypatch.setattr(
        "iitk_api_integration.service.queue_image_post_processing",
        lambda image_ids, **kwargs: queued.extend(image_ids) or len(list(image_ids)),
    )

    result = _persist_session(runtime, source("partial", 1, ("primary",)), inventory("primary"), {})

    assert queued == []
    assert result["images_post_processing_queued"] == 0
