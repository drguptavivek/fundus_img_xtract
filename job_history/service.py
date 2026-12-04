"""Move terminal job history into atomic, lossless archive snapshots."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, exists, func, select

from auth.utils import utcnow
from models import DatasetExport, Job, JobItem
from .models import ArchivedJob
from db_transaction_manager import transaction_scope

RETENTION_DAYS = 30
TERMINAL_JOBS = {"done", "completed", "success", "partial", "partial_error", "error", "failed", "cancelled", "canceled"}
# Failed terminal jobs may retain never-started queued children. Preserve their
# historical state verbatim, while excluding processing or unknown item states.
ARCHIVABLE_ITEMS = {"queued", "ok", "done", "completed", "success", "error", "failed", "skipped", "rejected", "duplicate", "cancelled", "canceled"}


@dataclass(frozen=True)
class ArchiveResult:
    jobs: int
    items: int


def drain_old_jobs(*, progress=None) -> ArchiveResult:
    """Drain all currently available history, committing every 200 jobs."""
    now = utcnow()
    total = ArchiveResult(0, 0)
    while True:
        with transaction_scope() as db:
            result = archive_old_jobs(db, now=now, limit=200)
        total = ArchiveResult(total.jobs + result.jobs, total.items + result.items)
        if result.jobs == 0:
            return total
        if progress:
            progress(total)


def archive_old_jobs(db, *, now: datetime | None = None, limit: int = 200) -> ArchiveResult:
    """Caller owns one short transaction; never move active or dataset-linked jobs."""
    now = now or utcnow()
    cutoff = now - timedelta(days=RETENTION_DAYS)
    unsafe_item = exists(select(JobItem.id).where(
        JobItem.job_id == Job.id,
        (~JobItem.state.in_(ARCHIVABLE_ITEMS))
        | (JobItem.started_at > cutoff) | (JobItem.finished_at > cutoff),
    ))
    linked_export = exists(select(DatasetExport.id).where(DatasetExport.job_id == Job.id))
    jobs = db.scalars(select(Job).where(
        Job.status.in_(TERMINAL_JOBS), Job.created_at < cutoff, Job.updated_at < cutoff,
        ~unsafe_item, ~linked_export,
    ).order_by(Job.id).limit(max(1, min(limit, 1000))).with_for_update(skip_locked=True)).all()
    item_count = 0
    archived_count = 0
    for job in jobs:
        # Lock children before rechecking eligibility; a worker's late update must
        # never be archived as if it were a completed old operation.
        items = db.scalars(select(JobItem).where(JobItem.job_id == job.id).order_by(JobItem.id)
                           .with_for_update().execution_options(populate_existing=True)).all()
        if any(item.state not in ARCHIVABLE_ITEMS or any(
            value is not None and value > cutoff for value in (item.started_at, item.finished_at)
        ) for item in items):
            continue
        job_snapshot = db.scalar(select(func.to_jsonb(Job.__table__.table_valued())).where(Job.id == job.id))
        item_snapshots = db.scalars(select(func.to_jsonb(JobItem.__table__.table_valued()))
                                    .where(JobItem.job_id == job.id).order_by(JobItem.id)).all()
        db.add(ArchivedJob(original_job_id=job.id, token=job.token, archived_at=now,
                           job_snapshot=job_snapshot, items_snapshot=list(item_snapshots)))
        db.flush()  # Persist the complete archive before deleting live history.
        db.execute(delete(JobItem).where(JobItem.job_id == job.id))
        db.delete(job)
        archived_count += 1
        item_count += len(items)
    db.flush()
    return ArchiveResult(archived_count, item_count)
