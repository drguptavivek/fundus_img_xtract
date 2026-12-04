from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from auth.utils import utcnow
from models import Job, JobItem
from remote_inference.batch_recovery import claim_batch, cleanup_abandoned_batches, is_stale, worker_snapshot


def test_progress_uses_latest_item_not_old_job_timestamp():
    now = utcnow()
    old = now - timedelta(hours=1)
    job = SimpleNamespace(status="processing", created_at=old, updated_at=old)
    assert not is_stale(job, [SimpleNamespace(started_at=old, finished_at=now)], now=now)
    assert is_stale(job, [SimpleNamespace(started_at=old, finished_at=None)], now=now)


def test_cleanup_preserves_completed_items_and_owned_batches(db_session):
    now = utcnow()
    old = now - timedelta(hours=1)
    job = Job(token=uuid4().hex, upload_type="encounter_set_madhunetra_dr_dme", status="processing", created_at=old, updated_at=old)
    db_session.add(job)
    db_session.flush()
    completed = JobItem(job_id=job.id, filename="encounter:1", state="ok", detail='{"run_id":99}', started_at=old, finished_at=old)
    unfinished = JobItem(job_id=job.id, filename="encounter:2", state="processing", started_at=old)
    queued = JobItem(job_id=job.id, filename="encounter:3", state="queued")
    db_session.add_all([completed, unfinished, queued])
    db_session.flush()
    assert cleanup_abandoned_batches(db_session, job.token, token=job.token, apply=True, now=now)[0]["celery_owned"]
    assert job.status == "processing"
    preview = cleanup_abandoned_batches(db_session, "{}", token=job.token, now=now)
    assert preview[0]["can_close"] and unfinished.state == "processing"
    rows = cleanup_abandoned_batches(db_session, "{}", token=job.token, apply=True, now=now)
    assert rows[0]["closed_items"] == 2
    assert job.status == "partial"
    assert completed.state == "ok" and completed.detail == '{"run_id":99}'
    assert queued.state == unfinished.state == "error"
    assert not claim_batch(db_session, job.token)


def test_inspection_fails_closed():
    inspector = SimpleNamespace(active=lambda: {"general": []}, reserved=lambda: None, scheduled=lambda: {"general": []})
    app = SimpleNamespace(control=SimpleNamespace(inspect=lambda **kwargs: inspector))
    with pytest.raises(ValueError, match="Incomplete"):
        worker_snapshot(app)


@pytest.mark.parametrize("kind", ["wadhwani_glaucoma_inference", "project_export"])
def test_explicit_queued_cleanup_requires_empty_worker_and_broker_snapshot(db_session, kind):
    old = utcnow() - timedelta(hours=1)
    job = Job(token=uuid4().hex, upload_type=kind, status="queued", created_at=old, updated_at=old)
    db_session.add(job)
    db_session.flush()
    item = JobItem(job_id=job.id, filename="pending", state="queued")
    db_session.add(item)
    db_session.flush()
    assert not cleanup_abandoned_batches(db_session, "", token=job.token, apply=True)[0]["can_close"]
    assert not cleanup_abandoned_batches(db_session, job.token, token=job.token, include_queued=True, apply=True)[0]["can_close"]
    assert job.status == "queued"
    result = cleanup_abandoned_batches(db_session, "", token=job.token, include_queued=True, apply=True)
    assert result[0]["closed_items"] == 1 and item.state == "error" and job.status == "error"
