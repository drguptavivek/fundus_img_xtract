from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from auth.utils import utcnow
from job_history.models import ArchivedJob
from job_history.service import archive_old_jobs
from models import Job, JobItem


def make_job(db, *, status="done", days=40, item_state="ok", recent_item=False):
    now = utcnow()
    old = now - timedelta(days=days)
    job = Job(token=uuid4().hex, upload_type="thumbnail_direct_original", status=status, created_at=old, updated_at=old, error="historical detail")
    db.add(job)
    db.flush()
    item = JobItem(job_id=job.id, filename="example", state=item_state, detail='{"result":"preserve"}',
                   started_at=old, finished_at=now if recent_item else old)
    db.add(item)
    db.flush()
    return job, item


def test_archive_moves_complete_job_and_item_snapshots(db_session):
    job, item = make_job(db_session)
    job_id, item_id, token = job.id, item.id, job.token
    result = archive_old_jobs(db_session)
    archive = db_session.scalar(select(ArchivedJob).where(ArchivedJob.token == token))
    assert result.jobs == 1 and result.items == 1
    assert archive.job_snapshot["id"] == job_id and archive.job_snapshot["error"] == "historical detail"
    assert archive.items_snapshot[0]["id"] == item_id
    assert archive.items_snapshot[0]["detail"] == '{"result":"preserve"}'
    assert db_session.scalar(select(Job.id).where(Job.id == job_id)) is None
    assert db_session.scalar(select(JobItem.id).where(JobItem.id == item_id)) is None
    assert archive_old_jobs(db_session).jobs == 0


@pytest.mark.parametrize("status,days,item_state,recent_item", [
    ("processing",40,"ok",False), ("queued",40,"queued",False),
    ("done",10,"ok",False), ("done",40,"processing",False), ("done",40,"ok",True),
])
def test_archive_preserves_active_recent_or_inconsistent_jobs(db_session, status, days, item_state, recent_item):
    job, _ = make_job(db_session, status=status, days=days, item_state=item_state, recent_item=recent_item)
    assert archive_old_jobs(db_session).jobs == 0
    assert db_session.get(Job, job.id) is job


def test_failed_parent_retains_queued_child_state_in_archive(db_session):
    job, _ = make_job(db_session, status="partial_error", item_state="queued")
    assert archive_old_jobs(db_session).jobs == 1
    archive = db_session.scalar(select(ArchivedJob).where(ArchivedJob.token == job.token))
    assert archive.items_snapshot[0]["state"] == "queued"


def test_archive_transaction_rollback_preserves_live_history(db_session):
    job, _ = make_job(db_session)
    token = job.token
    with pytest.raises(RuntimeError):
        with db_session.begin_nested():
            assert archive_old_jobs(db_session).jobs == 1
            raise RuntimeError("rollback")
    assert db_session.scalar(select(Job.id).where(Job.token == token)) is not None
    assert db_session.scalar(select(ArchivedJob.id).where(ArchivedJob.token == token)) is None


def test_archive_keeps_dataset_export_references(db_session, core_test_data):
    from models import CuratedDataset, DatasetExport
    job, _ = make_job(db_session)
    dataset = CuratedDataset(name="Archive link", purpose="test", filters_json="{}", disease_id=core_test_data["glaucoma"].id)
    db_session.add(dataset)
    db_session.flush()
    db_session.add(DatasetExport(dataset_id=dataset.id, job_id=job.id))
    db_session.flush()
    assert archive_old_jobs(db_session).jobs == 0
    assert db_session.get(Job, job.id) is job


def test_migration_downgrade_restores_archived_history(db_session):
    import importlib
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    migration = importlib.import_module("migrations.versions.1d2bc6a2f2cb_archive_terminal_job_history")
    job, item = make_job(db_session)
    job_id, item_id, token = job.id, item.id, job.token
    assert archive_old_jobs(db_session).jobs == 1
    with Operations.context(MigrationContext.configure(db_session.connection())):
        migration.downgrade()
        assert db_session.scalar(select(Job.token).where(Job.id == job_id)) == token
        assert db_session.scalar(select(JobItem.detail).where(JobItem.id == item_id)) == '{"result":"preserve"}'
        migration.upgrade()
        migration.upgrade()  # Idempotent create/index checks.


def test_drain_continues_past_four_thousand_jobs(monkeypatch):
    from contextlib import contextmanager
    from job_history import service
    commits = []
    @contextmanager
    def transaction():
        yield None
        commits.append(True)
    batches = iter([service.ArchiveResult(200, 300)] * 21 + [service.ArchiveResult(0, 0)])
    monkeypatch.setattr(service, "transaction_scope", transaction)
    monkeypatch.setattr(service, "archive_old_jobs", lambda db, **kwargs: next(batches))
    progress = []
    result = service.drain_old_jobs(progress=progress.append)
    assert result == service.ArchiveResult(4200, 6300)
    assert len(commits) == 22 and progress[-1] == result
