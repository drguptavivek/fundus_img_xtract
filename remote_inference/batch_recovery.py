"""Read-only stale-job detection and explicit closure of abandoned DR/DME batches."""
import json
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from auth.utils import utcnow
from models import Job, JobItem

DR_DME_JOB_TYPE = "encounter_set_madhunetra_dr_dme"
STALE_AFTER = timedelta(minutes=15)
ACTIVE = {"queued", "processing"}


def is_stale(job, items, *, now=None):
    if job.status not in ACTIVE:
        return False
    progress = [value for value in (job.updated_at, job.created_at) if value is not None]
    for item in items:
        progress.extend(value for value in (item.started_at, item.finished_at) if value is not None)
    return bool(progress and max(progress) <= (now or utcnow()) - STALE_AFTER)


def close_abandoned_batch(db, token, *, now=None):
    """Caller must first confirm Celery does not own this token; never alters runs/grades."""
    now = now or utcnow()
    job = db.scalar(select(Job).where(Job.token == token).with_for_update().execution_options(populate_existing=True))
    if job is None or job.upload_type != DR_DME_JOB_TYPE:
        raise ValueError("DR/DME batch not found.")
    items = db.scalars(select(JobItem).where(JobItem.job_id == job.id).with_for_update().execution_options(populate_existing=True)).all()
    if not is_stale(job, items, now=now):
        raise ValueError("Batch is terminal or has made progress within the last 15 minutes.")
    changed = 0
    for item in items:
        if item.state in ACTIVE:
            item.state = "error"
            item.finished_at = now
            item.detail = json.dumps({"message": "Operator closed an interrupted batch; any remote submission outcome must be reconciled before retry.", "error_code": "worker_interrupted"})
            changed += 1
    job.status = "partial" if any(item.state == "ok" for item in items) else "error"
    job.error = f"Operator closed interrupted batch: {changed} unfinished item(s). Completed results preserved."
    job.updated_at = now
    db.flush()
    return changed


def worker_snapshot(app, *, required_node=None):
    """Fail closed unless active, reserved and scheduled inspections all respond."""
    inspector = app.control.inspect(timeout=5)
    snapshots = [inspector.active(), inspector.reserved(), inspector.scheduled()]
    if any(not snapshot for snapshot in snapshots) or any(set(snapshot) != set(snapshots[0]) for snapshot in snapshots):
        raise ValueError("Incomplete Celery inspection; no jobs will be closed.")
    if required_node and required_node not in snapshots[0]:
        raise ValueError("General worker did not respond; no jobs will be closed.")
    return json.dumps(snapshots, default=str)


def cleanup_abandoned_batches(db, snapshot, *, now=None, token=None, apply=False):
    """Inspect stale candidates; close only DR/DME jobs with no Celery owner."""
    now = now or utcnow()
    query = select(Job).options(selectinload(Job.items)).where(Job.status.in_(ACTIVE), Job.updated_at <= now - STALE_AFTER)
    if token:
        query = query.where(Job.token == token)
    rows = []
    for job in db.scalars(query):
        if not is_stale(job, job.items, now=now):
            continue
        owned = job.token in snapshot
        # Queued-only jobs can still be in the broker; leave those alone.
        eligible = job.upload_type == DR_DME_JOB_TYPE and job.status == "processing" and not owned
        rows.append({"token": job.token, "type": job.upload_type, "status": job.status,
                     "celery_owned": owned, "can_close": eligible,
                     "completed": sum(item.state == "ok" for item in job.items),
                     "unfinished": sum(item.state in ACTIVE for item in job.items)})
        if apply and eligible:
            try:
                rows[-1]["closed_items"] = close_abandoned_batch(db, job.token, now=now)
            except ValueError:
                rows[-1]["skipped"] = "Progress changed; left untouched."
    return rows


def claim_batch(db, token):
    """Do not resurrect a terminal job if an old broker delivery returns."""
    job = db.scalar(select(Job).where(Job.token == token).with_for_update())
    if job is None or job.status not in ACTIVE:
        return False
    job.status = "processing"
    job.updated_at = utcnow()
    db.flush()
    return True
