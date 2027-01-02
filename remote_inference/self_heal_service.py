"""Recover interrupted Wadhwani jobs and scan for missed inference submissions."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any

from redis import Redis
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from auth.utils import utcnow
from db_transaction_manager import transaction_scope
from models import EncounterSetImage, Job, PatientEncounters
from remote_inference.batch_recovery import broker_snapshot, worker_snapshot
from remote_inference.job_service import (
    WADHWANI_ENCOUNTER_SET_JOB_TYPE,
    is_job_resumable,
    resume_interrupted_wadhwani_job_system,
)
from remote_inference.models import ProjectAutomatedRemoteInferenceRule, ProjectEncounterAIWorkflow
from utils.log_sanitize import sanitize_log_value
from utils.redis_connection import build_redis_url

LOGGER = logging.getLogger("remote_inference.self_heal")
DEFAULT_GAP_DAYS = 2
MAX_GAP_DAYS = 30
CHUNK_SIZE = 200
MAX_ENCOUNTERS_PER_RUN = 2000
CURSOR_KEY = "wai-inference-self-heal:cursor"
BACKFILL_LOCK_KEY = "wai-inference-self-heal:lock"
RECOVERY_PRIORITY = 9  # The Redis broker serves ordinary submissions first.


def resume_stale_jobs(*, required_node: str) -> dict[str, int]:
    """Resume only inactive batches with no outstanding Celery delivery."""
    from celery_app import celery_app

    with transaction_scope() as db:
        jobs = db.scalars(
            select(Job).options(selectinload(Job.items)).where(
                Job.upload_type == WADHWANI_ENCOUNTER_SET_JOB_TYPE,
                Job.status == "processing",
            )
        ).all()
        now = utcnow()
        stale = [job.token for job in jobs if is_job_resumable(job, job.items, now=now)]

    resumed = 0
    if stale:
        try:
            workers = worker_snapshot(celery_app, required_node=required_node)
            broker = broker_snapshot(celery_app)
        except Exception:
            LOGGER.warning("WAI self-heal skipped resume because Celery ownership could not be verified", exc_info=True)
            return {"stale": len(stale), "resumed": 0, "skipped": len(stale)}

        for token in stale:
            if token in workers or token in broker:
                continue
            result = resume_interrupted_wadhwani_job_system(job_token=token, delivery_priority=RECOVERY_PRIORITY)
            if result.success:
                resumed += 1
            else:
                LOGGER.info(
                    "WAI self-heal skipped job=%s reason=%s",
                    sanitize_log_value(token), sanitize_log_value(result.message),
                )
    return {"stale": len(stale), "resumed": resumed, "skipped": len(stale) - resumed}


def projects_with_automation() -> set[int]:
    with transaction_scope() as db:
        rule_projects = set(db.scalars(
            select(ProjectAutomatedRemoteInferenceRule.project_id).where(
                ProjectAutomatedRemoteInferenceRule.active.is_(True)
            )
        ))
        workflow_projects = set(db.scalars(
            select(ProjectEncounterAIWorkflow.project_id).where(
                ProjectEncounterAIWorkflow.active.is_(True),
                ProjectEncounterAIWorkflow.automatic_enabled.is_(True),
            )
        ))
    return rule_projects | workflow_projects


def recent_encounters(
    project_ids: set[int], *, cutoff: datetime, through: datetime, after_id: int, limit: int,
) -> list[tuple[int, int]]:
    with transaction_scope() as db:
        rows = db.execute(
            select(PatientEncounters.id, PatientEncounters.project_id)
            .where(
                PatientEncounters.project_id.in_(project_ids),
                PatientEncounters.is_set_based.is_(True),
                # Use local image ingestion time so recently imported older exams are eligible.
                PatientEncounters.encounter_set_images.any(
                    (EncounterSetImage.created_at >= cutoff)
                    & (EncounterSetImage.created_at <= through)
                ),
                PatientEncounters.id > after_id,
            )
            .order_by(PatientEncounters.id)
            .limit(limit)
        )
        return [(encounter_id, project_id) for encounter_id, project_id in rows]


def backfill_recent_gaps(*, days: int = DEFAULT_GAP_DAYS) -> dict[str, Any]:
    """Continue the current bounded scan, or start a fresh one after it finishes."""
    from celery_app import celery_app
    from remote_inference.encounter_service import enqueue_automatic_encounters
    from services.encounter_set_ai_inference import enqueue_wadhwani_for_encounter_ids

    summary = {"projects": 0, "encounters_scanned": 0, "madhunetra_queued": 0, "wadhwani_queued": 0, "errors": 0}
    client = Redis.from_url(build_redis_url(), socket_timeout=5, socket_connect_timeout=5)
    lock = client.lock(BACKFILL_LOCK_KEY, timeout=celery_app.conf.task_time_limit + 60)
    if not lock.acquire(blocking=False):
        return {**summary, "skipped": "backfill_already_running"}
    try:
        cursor = client.get(CURSOR_KEY)
        if cursor:
            after_id, cutoff_value, through_value = json.loads(cursor)
            cutoff = datetime.fromisoformat(cutoff_value)
            through = datetime.fromisoformat(through_value)
        else:
            after_id = 0
            through = utcnow()
            cutoff = through - timedelta(days=max(1, min(int(days), MAX_GAP_DAYS)))
        rows = recent_encounters(
            projects_with_automation(),
            cutoff=cutoff, through=through, after_id=after_id, limit=MAX_ENCOUNTERS_PER_RUN + 1,
        )
        page = rows[:MAX_ENCOUNTERS_PER_RUN]
        summary["projects"] = len({project_id for _, project_id in page})
        summary["encounters_scanned"] = len(page)
        for offset in range(0, len(page), CHUNK_SIZE):
            chunk = page[offset:offset + CHUNK_SIZE]
            ids = [encounter_id for encounter_id, _ in chunk]
            try:
                dr = enqueue_automatic_encounters(ids, user_id=None, delivery_priority=RECOVERY_PRIORITY)
                summary["madhunetra_queued"] += dr["madhunetra_encounters_queued"]
            except Exception:
                summary["errors"] += 1
                LOGGER.exception("WAI self-heal DR/DME enqueue failed at encounter ID %s", ids[0])
            try:
                gl = enqueue_wadhwani_for_encounter_ids(
                    ids, user_id=None, include_all_trigger_timings=True, delivery_priority=RECOVERY_PRIORITY,
                )
                summary["wadhwani_queued"] += gl["wadhwani_tasks_queued"]
            except Exception:
                summary["errors"] += 1
                LOGGER.exception("WAI self-heal glaucoma enqueue failed at encounter ID %s", ids[0])
            client.set(CURSOR_KEY, json.dumps([ids[-1], cutoff.isoformat(), through.isoformat()]))
        if len(rows) <= MAX_ENCOUNTERS_PER_RUN:
            client.delete(CURSOR_KEY)
        return summary
    finally:
        lock.release()


def run_self_heal(*, days: int = DEFAULT_GAP_DAYS, required_node: str) -> dict[str, Any]:
    return {"resume": resume_stale_jobs(required_node=required_node), "backfill": backfill_recent_gaps(days=days)}
