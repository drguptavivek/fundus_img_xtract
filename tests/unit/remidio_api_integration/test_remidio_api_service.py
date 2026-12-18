import pytest
from datetime import date

from remidio_api_integration.errors import RemidioConfigError
from remidio_api_integration import service
from remidio_api_integration.service import upsert_routing_rule
from models import RemidioConnection


def test_self_healing_window_is_inclusive_and_bounded():
    today = date(2026, 10, 28)

    assert service._self_healing_window(today, days=8) == (date(2026, 10, 21), today)
    assert service._self_healing_window(today, days=30) == (date(2026, 9, 29), today)
    assert service._self_healing_window(today, days=0) == (today, today)
    assert service._self_healing_window(today, days=500) == (date(2026, 7, 31), today)


def test_daily_self_healing_uses_rolling_eight_day_mode(monkeypatch):
    captured = {}

    def fake_create(*, days, mode):
        captured.update(days=days, mode=mode)
        return {"queued": []}

    monkeypatch.setattr(service, "create_self_healing_project_sync_jobs", fake_create)

    assert service.create_daily_self_healing_project_sync_jobs() == {"queued": []}
    assert captured == {"days": 8, "mode": "self_heal_daily_8_day"}


def test_weekly_self_healing_uses_rolling_thirty_day_mode(monkeypatch):
    captured = {}

    def fake_create(*, days, mode):
        captured.update(days=days, mode=mode)
        return {"queued": []}

    monkeypatch.setattr(service, "create_self_healing_project_sync_jobs", fake_create)

    assert service.create_weekly_audit_project_sync_jobs() == {"queued": []}
    assert captured == {"days": 30, "mode": "self_heal_weekly_30_day"}


def test_remidio_post_processing_dispatches_every_workflow(monkeypatch):
    ingest_result = {"groups": [{"ingest": {"exams": []}}]}
    calls = []

    monkeypatch.setattr(
        service,
        "_queue_encounter_set_image_post_processing",
        lambda result, *, user_id: calls.append(("images", result, user_id)) or {"images_queued": 2},
    )
    monkeypatch.setattr(
        service,
        "_queue_encounter_set_attachment_pdf_ocr",
        lambda result, *, user_id: calls.append(("pdf", result, user_id)) or {"pdf_ocr_queued": 1},
    )
    monkeypatch.setattr(
        service,
        "_queue_encounter_set_ai_inference",
        lambda result, *, user_id: calls.append(("ai", result, user_id)) or {"wadhwani_tasks_queued": 3},
    )
    queued = service._queue_remidio_api_post_processing(ingest_result, user_id=41)

    assert queued == {
        "images_queued": 2,
        "pdf_ocr_queued": 1,
        "wadhwani_tasks_queued": 3,
    }
    assert calls == [
        ("ai", ingest_result, 41),
        ("images", ingest_result, 41),
        ("pdf", ingest_result, 41),
    ]


def test_remidio_post_processing_keeps_already_dispatched_exam_results(monkeypatch):
    result = {"intake_inference": {"wadhwani_tasks_queued": 2}}
    monkeypatch.setattr(service, "_queue_encounter_set_image_post_processing", lambda *args, **kwargs: {})
    monkeypatch.setattr(service, "_queue_encounter_set_attachment_pdf_ocr", lambda *args, **kwargs: {})
    ai = pytest.fail
    monkeypatch.setattr(service, "_queue_encounter_set_ai_inference", lambda *args, **kwargs: ai("Already queued"))

    assert service._queue_remidio_api_post_processing(result) == {"wadhwani_tasks_queued": 2}


def test_upsert_routing_rule_requires_site_custom_identifier(db_session, core_test_data):
    lab_unit = core_test_data["lab_unit"]
    camera = core_test_data["camera"]
    connection = RemidioConnection(
        name="Test Remidio",
        base_url="https://example.test",
        client_name="PACS_GATEWAY",
        client_identification_token_encrypted="encrypted",
        email_encrypted="encrypted",
        password_encrypted="encrypted",
        secret_salt="a" * 64,
        active=True,
    )
    db_session.add(connection)
    db_session.flush()

    with pytest.raises(RemidioConfigError, match="site_custom_identifier"):
        upsert_routing_rule(
            db_session,
            {
                "remidio_connection_id": connection.id,
                "site_custom_identifier": "",
                "remidio_device_type": "FOP",
                "project_id": 1,
                "lab_unit_id": lab_unit.id,
                "camera_id": camera.id,
            },
        )


@pytest.mark.parametrize("mode", [*sorted(service.SCHEDULED_PROJECT_SYNC_MODES), "historical_manual"])
def test_reauthorize_scheduled_job_accepts_flat_and_finished_items(monkeypatch, mode):
    import json
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from remidio_api_integration import service

    flat = json.dumps({"mode": mode, "project_id": 1})
    done = json.dumps({"request": {"mode": mode}, "result": {}})
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [(flat,), (done,)]
    monkeypatch.setattr(service, "_eligible_project_ids_for_auto_sync", lambda _db: [1])
    job = SimpleNamespace(id=1, project_id=1, uploader_user_id=None)

    if mode == "historical_manual":
        with pytest.raises(RemidioConfigError):
            service._reauthorize_project_sync_job(db, job)
    else:
        service._reauthorize_project_sync_job(db, job)
