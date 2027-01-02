import importlib.util
from contextlib import nullcontext
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from auth.utils import utcnow
from celery_tasks.tasks import iitk_tasks
from iitk_api_integration import service as iitk_service


def _migration():
    path = Path("migrations/versions/f2b4d6a8c0e1_add_iitk_and_wai_self_heal_beat_schedules.py")
    spec = importlib.util.spec_from_file_location("self_heal_beat_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_self_heal_beat_rows_roundtrip_and_idempotent(db_session):
    migration = _migration()
    count = lambda n: db_session.execute(text("SELECT count(*) FROM celery_beat_schedules WHERE name=:n"), {"n": n}).scalar()
    with Operations.context(Operations(MigrationContext.configure(db_session.connection())).migration_context):
        migration.upgrade()
        migration.upgrade()
        assert all(count(item["name"]) == 1 for item in migration.SCHEDULES)
        row = db_session.execute(text(
            "SELECT queue, schedule_type, interval_seconds FROM celery_beat_schedules WHERE name='wai-inference-self-heal'"
        )).one()
        assert tuple(row) == ("wadhwani", "interval", 1200)
        prospective = db_session.execute(text(
            "SELECT crontab_minute, crontab_hour FROM celery_beat_schedules "
            "WHERE name='iitk-api-prospective-sync-minutely'"
        )).one()
        assert tuple(prospective) == ("*", "*")
        migration.downgrade()
        assert count(migration.FORMER_PROSPECTIVE_NAME) == 1
        assert all(count(item["name"]) == 0 for item in migration.SCHEDULES)


def test_iitk_self_heal_queues_window_for_each_active_config(monkeypatch):
    sent = []

    class _Task:
        id = "t"

    monkeypatch.setattr(
        "celery_tasks.tasks.iitk_tasks.run_iitk_config_sync_task.delay",
        lambda *args: sent.append(args) or _Task(),
    )
    monkeypatch.setattr(iitk_service, "get_db_session", _FakeSession([(4,), (9,)]))
    result = iitk_service.queue_self_heal_syncs(days=8, mode="self_heal_daily")
    expected = (utcnow().date() - timedelta(days=7)).isoformat()
    assert result["since_date"] == expected
    assert sent == [(4, False, expected), (9, False, expected)]


def test_iitk_task_passes_since_date(monkeypatch):
    seen = {}
    monkeypatch.setattr(iitk_tasks, "sync_config", lambda cid, full=False, since_date=None: seen.update(since=since_date) or {"config_id": cid})
    iitk_tasks.run_iitk_config_sync_task.run(3, False, "2026-12-01")
    assert seen["since"] == date(2026, 12, 1)


class _FakeSession:
    def __init__(self, rows):
        self.rows = rows

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *_a, **_k):
        return self

    def all(self):
        return self.rows


@pytest.fixture
def wai_backfill(monkeypatch):
    from remote_inference import self_heal_service as svc

    state = {}
    client = MagicMock()
    client.lock.return_value.acquire.return_value = True
    client.get.side_effect = state.get
    client.set.side_effect = state.__setitem__
    client.delete.side_effect = lambda key: state.pop(key, None)
    monkeypatch.setattr(svc.Redis, "from_url", lambda *args, **kwargs: client)
    monkeypatch.setattr(svc, "projects_with_automation", lambda: {7, 8})
    return svc, state


def test_wai_backfill_advances_across_projects_and_preserves_window(monkeypatch, wai_backfill):
    from remote_inference import encounter_service as enc
    from services import encounter_set_ai_inference as ai

    svc, state = wai_backfill
    rows = [(1, 7), (2, 7), (3, 8)]
    windows = []
    seen = []

    def recent(project_ids, *, cutoff, through, after_id, limit):
        assert project_ids == {7, 8}
        windows.append((cutoff, through))
        return [row for row in rows if row[0] > after_id][:limit]

    monkeypatch.setattr(svc, "MAX_ENCOUNTERS_PER_RUN", 2)
    monkeypatch.setattr(svc, "recent_encounters", recent)
    monkeypatch.setattr(enc, "enqueue_automatic_encounters", lambda ids, **kw: {"madhunetra_encounters_queued": 0})

    def glaucoma(ids, **kwargs):
        assert kwargs["include_all_trigger_timings"]
        assert kwargs["delivery_priority"] == 9
        seen.extend(ids)
        return {"wadhwani_tasks_queued": len(ids)}

    monkeypatch.setattr(ai, "enqueue_wadhwani_for_encounter_ids", glaucoma)

    assert svc.backfill_recent_gaps()["encounters_scanned"] == 2
    assert svc.CURSOR_KEY in state
    assert svc.backfill_recent_gaps()["encounters_scanned"] == 1
    assert svc.CURSOR_KEY not in state
    assert seen == [1, 2, 3]
    assert windows[0] == windows[1]


def test_wai_dr_dme_failure_still_attempts_glaucoma(monkeypatch, wai_backfill):
    from remote_inference import encounter_service as enc
    from services import encounter_set_ai_inference as ai

    svc, _ = wai_backfill
    monkeypatch.setattr(svc, "recent_encounters", lambda *_args, **_kwargs: [(1, 7)])

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("Unavailable")

    monkeypatch.setattr(enc, "enqueue_automatic_encounters", unavailable)
    monkeypatch.setattr(ai, "enqueue_wadhwani_for_encounter_ids", lambda ids, **kw: {"wadhwani_tasks_queued": 1})

    result = svc.backfill_recent_gaps()
    assert result["errors"] == 1
    assert result["wadhwani_queued"] == 1


@pytest.mark.parametrize("inspection_fails", [False, True])
def test_wai_resume_checks_worker_and_broker_ownership(monkeypatch, inspection_fails):
    from remote_inference import self_heal_service as svc

    db_context = MagicMock()
    db_context.__enter__.return_value.scalars.return_value.all.return_value = [
        SimpleNamespace(token=token, items=[]) for token in ("worker-owned", "broker-owned", "abandoned")
    ]
    monkeypatch.setattr(svc, "transaction_scope", lambda: db_context)
    monkeypatch.setattr(svc, "is_job_resumable", lambda *args, **kwargs: True)
    worker = MagicMock(return_value="worker-owned")
    if inspection_fails:
        worker.side_effect = ValueError("Incomplete worker inspection")
    monkeypatch.setattr(svc, "worker_snapshot", worker)
    monkeypatch.setattr(svc, "broker_snapshot", lambda app: "broker-owned")
    resume = MagicMock(return_value=SimpleNamespace(success=True))
    monkeypatch.setattr(svc, "resume_interrupted_wadhwani_job_system", resume)

    result = svc.resume_stale_jobs(required_node="celery@worker")

    assert result == {"stale": 3, "resumed": int(not inspection_fails), "skipped": 2 + int(inspection_fails)}
    if inspection_fails:
        resume.assert_not_called()
    else:
        resume.assert_called_once_with(job_token="abandoned", delivery_priority=9)


def test_wai_recent_encounters_use_image_ingestion_time(db_session, monkeypatch):
    from models import EncounterSetImage, PatientEncounters, Project
    from remote_inference import self_heal_service as svc

    project = Project(title="WAI scan", code="WAI_SCAN", active=True)
    other_project = Project(title="Other", code="WAI_OTHER", active=True)
    db_session.add_all([project, other_project])
    db_session.flush()
    through = utcnow()
    cutoff = through - timedelta(days=2)

    def add_encounter(owner, image_times, *, is_set_based=True):
        encounter = PatientEncounters(
            name="Test", patient_id="WAI-1", capture_date="2024-01-01",
            capture_date_dt=date(2024, 1, 1), project_id=owner.id, is_set_based=is_set_based,
        )
        db_session.add(encounter)
        db_session.flush()
        db_session.add_all(
            EncounterSetImage(
                patient_encounter_id=encounter.id, spatial_position=position,
                original_filename="image.jpg", folder_rel="test", created_at=created_at,
            )
            for position, created_at in enumerate(image_times, start=1)
        )
        return encounter

    first = add_encounter(project, [cutoff, through])
    second = add_encounter(project, [through])
    add_encounter(project, [cutoff - timedelta(seconds=1), through + timedelta(seconds=1)])
    add_encounter(project, [])
    add_encounter(project, [through], is_set_based=False)
    add_encounter(other_project, [through])
    db_session.flush()
    monkeypatch.setattr(svc, "transaction_scope", lambda: nullcontext(db_session))

    def scan(after_id, limit):
        return svc.recent_encounters({project.id}, cutoff=cutoff, through=through, after_id=after_id, limit=limit)

    assert scan(0, 10) == [(first.id, project.id), (second.id, project.id)]
    assert scan(0, 1) == [(first.id, project.id)]
    assert scan(first.id, 1) == [(second.id, project.id)]
