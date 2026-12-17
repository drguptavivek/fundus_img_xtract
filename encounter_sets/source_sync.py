"""Queue and monitor provider refreshes from the EncounterSet Browser."""

from __future__ import annotations

import json
from datetime import date, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from auth.utils import utcnow
from authz.project_access import can_sync_remidio
from db_transaction_manager import get_db_session
from encounter_sets.source_sync_actions import EXISTING_ACTIONS, FETCH_MISSING, UPDATE_FILES, UPDATE_METADATA
from iitk_api_integration.models import IITKApiProjectConfig
from models import Job, JobItem, Project, User
from remidio_api_integration import service as remidio
from utils.log_sanitize import sanitize_log_value


IITK_JOB_TYPE = "iitk encounter source sync"
IITK_TASK = "celery_tasks.tasks.iitk_tasks.run_iitk_date_sync_job_task"
MODES = EXISTING_ACTIONS | {FETCH_MISSING}


class SourceSyncError(ValueError):
    """Invalid selection or source access."""


def _iitk_config(db, project_id):
    return db.scalar(select(IITKApiProjectConfig).where(
        IITKApiProjectConfig.project_id == project_id, IITKApiProjectConfig.active.is_(True),
    ))


def has_project_sources(db, project_id: int) -> bool:
    return bool(remidio._project_route_groups(db, project_id) or _iitk_config(db, project_id))


def create_jobs(db, *, project_id: int, user: User, payload: dict) -> dict[str, int]:
    project = db.get(Project, project_id)
    if project is None or not project.active or not can_sync_remidio(db, user, project_id=project_id):
        raise SourceSyncError("This source sync requires project-wide access.")
    mode = payload.get("mode")
    if not isinstance(mode, str) or mode not in MODES:
        raise SourceSyncError("Choose a supported source sync action.")
    try:
        start = date.fromisoformat(payload.get("start_date", ""))
        end = date.fromisoformat(payload.get("end_date", ""))
    except (ValueError, TypeError) as exc:
        raise SourceSyncError("Start and end dates must use YYYY-MM-DD.") from exc
    if end < start:
        raise SourceSyncError("End date must be on or after start date.")

    jobs = {}
    if remidio._project_route_groups(db, project_id):
        job = remidio.create_project_sync_job(
            db, project_id=project_id, payload={**payload, "limit": 200},
            requested_by_user_id=user.id, requested_by_username=user.username,
        )
        jobs["remidio"] = job["job_id"]
    config = _iitk_config(db, project_id)
    if config:
        job = Job(
            token=f"iitk-source-sync-{uuid4()}", status="queued", upload_type=IITK_JOB_TYPE,
            upload_kind="encounter_set", project_id=project_id, uploader_user_id=user.id,
            uploader_username=user.username,
        )
        db.add(job)
        db.flush()
        for offset in range((end - start).days + 1):
            day = (end - timedelta(days=offset)).isoformat()
            db.add(JobItem(
                job_id=job.id, filename=f"IITK source sync {day}", state="queued",
                detail=json.dumps({"config_id": config.id, "date": day, "mode": mode}),
                uploader_user_id=user.id, uploader_username=user.username,
                source_type=IITK_JOB_TYPE, source_id=config.id,
            ))
        jobs["iitk"] = job.id
    if not jobs:
        raise SourceSyncError("No active source is configured for this project.")
    return jobs


def dispatch(jobs: dict[str, int], *, user_id: int) -> None:
    from utils.celery_helpers import celery_enabled, enqueue_task

    if "remidio" in jobs:
        remidio.enqueue_project_sync_job(jobs["remidio"], user_id=user_id)
    if "iitk" in jobs:
        if celery_enabled():
            enqueue_task(IITK_TASK, jobs["iitk"], user_id=user_id)
        else:
            run_iitk_job(jobs["iitk"], user_id=user_id)


def job_progress(db, *, project_id: int, user: User, job_ids: list[int]) -> list[dict]:
    if not can_sync_remidio(db, user, project_id=project_id):
        raise SourceSyncError("Source sync progress is outside your project scope.")
    jobs = db.scalars(select(Job).options(selectinload(Job.items)).where(
        Job.id.in_(job_ids), Job.project_id == project_id,
        Job.upload_type.in_([remidio.REMIDIO_API_PROJECT_SYNC_UPLOAD_TYPE, IITK_JOB_TYPE]),
    ).order_by(Job.id)).all()
    progress = []
    for job in jobs:
        results = [(item, remidio._job_item_result(item)) for item in job.items]
        metadata_id_lists = []
        for _, result in results:
            metadata_id_lists.append(result.get("metadata_record_ids_updated"))
            metadata_id_lists.extend(
                (group.get("pull") or {}).get("metadata_record_ids_updated") for group in result.get("groups", [])
            )
        recorded_lists = [ids for ids in metadata_id_lists if ids is not None]
        progress.append({
            "source": "IIT-K" if job.upload_type == IITK_JOB_TYPE else "Remidio",
            "status": job.status,
            "total": len(job.items),
            "finished": sum(item.state in {"completed", "failed", "cancelled"} for item in job.items),
            "failed": sum(
                item.state == "failed" or (
                    item.state == "completed" and (
                        remidio._sync_result_has_errors(result) or bool(result.get("failed"))
                    )
                ) for item, result in results
            ),
            "metadata_records_updated": len({record_id for ids in recorded_lists for record_id in ids})
            if recorded_lists else None,
            "error": job.error if job.status in {"failed", "partial_error"} else None,
        })
    return progress


def run_iitk_job(job_id: int, *, user_id: int | None = None) -> dict:
    from iitk_api_integration.service import sync_date_range

    with get_db_session() as db:
        job = db.scalar(select(Job).where(Job.id == job_id, Job.upload_type == IITK_JOB_TYPE).with_for_update())
        if job is None or job.status in {"completed", "cancelled", "partial_error", "failed"}:
            return {"job_id": job_id, "status": job.status if job else "missing"}
        if user_id is None or user_id != job.uploader_user_id:
            raise SourceSyncError("The queued actor does not match the IITK job owner.")
        if job.status == "processing":
            return {"job_id": job_id, "status": "processing"}
        job.status = "processing"
        project_id = job.project_id
        item_ids = [item.id for item in sorted(job.items, key=lambda item: item.id)]

    failed = 0
    for item_id in item_ids:
        with get_db_session() as db:
            job = db.get(Job, job_id)
            if job.status == "cancelled":
                return {"job_id": job_id, "status": "cancelled"}
            item = db.get(JobItem, item_id)
            request = json.loads(item.detail)
            item.state = "processing"
            item.started_at = utcnow()
        try:
            with get_db_session() as db:
                actor = db.get(User, user_id)
                config = _iitk_config(db, project_id)
                if actor is None or not can_sync_remidio(db, actor, project_id=project_id):
                    raise SourceSyncError("The requesting user no longer has access to this project.")
                if config is None or config.id != request["config_id"]:
                    raise SourceSyncError("The IITK source is no longer configured for this project.")
            mode = request["mode"]
            day = date.fromisoformat(request["date"])
            result = sync_date_range(
                request["config_id"], start_date=day, end_date=day,
                existing_only=mode in EXISTING_ACTIONS,
                update_metadata=mode != UPDATE_FILES,
                update_files=mode != UPDATE_METADATA,
                dry_run=False, actor_user_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001
            result = {"failed": 1, "error": sanitize_log_value(exc)}
        failed += bool(result["failed"])
        with get_db_session() as db:
            item = db.get(JobItem, item_id)
            item.state = "failed" if result["failed"] else "completed"
            item.detail = json.dumps({"request": request, "result": result})
            item.finished_at = utcnow()

    status = "completed" if not failed else "failed" if failed == len(item_ids) else "partial_error"
    with get_db_session() as db:
        job = db.get(Job, job_id)
        if job.status != "cancelled":
            job.status = status
            job.error = f"{failed} IITK date(s) had errors." if failed else None
            job.updated_at = utcnow()
    return {"job_id": job_id, "status": status}
