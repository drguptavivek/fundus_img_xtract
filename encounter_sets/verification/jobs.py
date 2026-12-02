"""Durable, scoped date/month verification jobs; no Flask request dependencies."""
from __future__ import annotations

import calendar
import json
import logging
from dataclasses import asdict, dataclass
from datetime import date
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from auth.utils import utcnow
from authz.project_access import can_sync_remidio
from db_transaction_manager import transaction_scope
from models import Job, JobItem, PatientEncounters, Project, User
from utils.celery_helpers import enqueue_task
from utils.log_sanitize import sanitize_log_value
from .service import VerificationError, finalize, scoped_encounters

JOB_TYPE = "encounter_set_bulk_verification"
ACTIVE = {"queued", "processing"}
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VerificationRequest:
    project_id: int
    start_date: date
    end_date: date

    @classmethod
    def parse(cls, project_id: int, payload: dict) -> "VerificationRequest":
        if not isinstance(payload, dict) or bool(payload.get("date")) == bool(payload.get("month")):
            raise VerificationError("Provide exactly one date (YYYY-MM-DD) or month (YYYY-MM).", status=400)
        try:
            if payload.get("date"):
                start = end = date.fromisoformat(payload["date"])
            else:
                raw = payload["month"]
                if not isinstance(raw, str) or len(raw) != 7:
                    raise ValueError()
                start = date.fromisoformat(raw + "-01")
                end = start.replace(day=calendar.monthrange(start.year, start.month)[1])
        except (ValueError, TypeError):
            raise VerificationError("Invalid date or month.", status=400) from None
        return cls(project_id, start, end)


@dataclass(frozen=True)
class VerificationJob:
    token: str
    project_id: int
    status: str
    total: int
    queued: int
    processing: int
    verified: int
    skipped: int
    failed: int
    dates: tuple[dict, ...]
    errors: tuple[dict, ...]
    error: str | None = None
    sampling_requested: int = 0
    sampling_selected: int = 0
    sampling_shortfall: int = 0
    sampling_unknown: int = 0
    sampling_busy: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def _authorize(db, user, project_id: int) -> None:
    # Shared gate for admins and project-wide PI/data-manager actions.
    if not user or not user.is_active or not can_sync_remidio(db, user, project_id=project_id):
        raise VerificationError("Admin or project-wide PI/data-manager permission is required for bulk verification.", status=403)


def _detail(item) -> dict:
    try:
        return json.loads(item.detail or "{}")
    except (ValueError, TypeError):
        return {}


def _serialize(job) -> VerificationJob:
    counts = {"queued": 0, "processing": 0, "verified": 0, "skipped": 0, "failed": 0}
    dates = {}
    errors = []
    sampling = {"sampling_requested": 0, "sampling_selected": 0, "sampling_shortfall": 0, "sampling_unknown": 0, "sampling_busy": 0}
    for item in job.items:
        detail = _detail(item)
        for allocation in detail.get("sampling", []):
            if allocation.get("selected") is None:
                sampling["sampling_unknown"] += 1
            else:
                sampling["sampling_requested"] += allocation["requested"]
                sampling["sampling_selected"] += allocation["selected"]
                sampling["sampling_shortfall"] += allocation.get("shortfall") or 0
            sampling["sampling_busy"] += allocation.get("reason") == "candidates_busy"
        state = "failed" if item.state == "error" else detail.get("outcome", "verified") if item.state == "ok" else item.state
        counts[state] = counts.get(state, 0) + 1
        capture_date = detail.get("capture_date", "unknown")
        day = dates.setdefault(capture_date, {"date": capture_date, "total": 0, "verified": 0, "skipped": 0, "failed": 0, "queued": 0, "processing": 0})
        day["total"] += 1
        day[state] = day.get(state, 0) + 1
        if state == "failed":
            errors.append({"encounter_uuid": item.source_uuid, "date": capture_date, "message": detail.get("message", "Verification failed.")})
    return VerificationJob(job.token, job.project_id, job.status, len(job.items), **counts, dates=tuple(dates[key] for key in sorted(dates)), errors=tuple(errors), error=job.error, **sampling)


def get_job(token: str, *, user_id: int) -> VerificationJob:
    with transaction_scope() as db:
        user = db.get(User, user_id)
        job = db.scalar(select(Job).options(selectinload(Job.items)).where(Job.token == token, Job.upload_type == JOB_TYPE))
        if job is None or (job.uploader_user_id != user_id and not (user and user.has_role("admin"))):
            raise VerificationError("Verification job not found.", status=404)
        _authorize(db, user, job.project_id)
        return _serialize(job)


def latest_job(project_id: int, *, user_id: int) -> VerificationJob | None:
    with transaction_scope() as db:
        user = db.get(User, user_id)
        _authorize(db, user, project_id)
        job = db.scalar(select(Job).options(selectinload(Job.items)).where(Job.project_id == project_id, Job.upload_type == JOB_TYPE, Job.uploader_user_id == user_id).order_by(Job.id.desc()).limit(1))
        return _serialize(job) if job else None


def create_job(selection: VerificationRequest, *, user_id: int, remote_ip: str | None = None) -> VerificationJob:
    with transaction_scope() as db:
        user = db.get(User, user_id)
        _authorize(db, user, selection.project_id)
        # Serialize submissions for this project; repeated clicks reuse the active job.
        if db.scalar(select(Project.id).where(Project.id == selection.project_id).with_for_update()) is None:
            raise VerificationError("Project not found.", status=404)
        existing = db.scalar(select(Job).options(selectinload(Job.items)).where(Job.project_id == selection.project_id, Job.uploader_user_id == user_id, Job.upload_type == JOB_TYPE, Job.status.in_(ACTIVE)).order_by(Job.id.desc()).limit(1))
        if existing:
            return _serialize(existing)
        encounters = scoped_encounters(db, user).filter(
            PatientEncounters.project_id == selection.project_id,
            PatientEncounters.is_set_based.is_(True),
            PatientEncounters.capture_date_dt >= selection.start_date,
            PatientEncounters.capture_date_dt <= selection.end_date,
        ).filter((PatientEncounters.encounter_verified_status.is_(None)) | (PatientEncounters.encounter_verified_status.notin_(("verified", "excluded")))).order_by(PatientEncounters.capture_date_dt, PatientEncounters.id).all()
        if not encounters:
            raise VerificationError("No pending EncounterSets in your verification scope for this date/month.", status=409)
        token = uuid4().hex
        job = Job(token=token, status="queued", upload_type=JOB_TYPE, upload_kind="encounter_set", project_id=selection.project_id, uploader_user_id=user.id, uploader_username=user.username, uploader_ip=remote_ip)
        db.add(job)
        db.flush()
        for encounter in encounters:
            db.add(JobItem(job_id=job.id, filename=f"encounter:{encounter.id}", state="queued", source_type="patient_encounter", source_id=encounter.id, source_uuid=encounter.uuid, uploader_user_id=user.id, uploader_username=user.username, uploader_ip=remote_ip, detail=json.dumps({"capture_date": encounter.capture_date_dt.isoformat()})))
    try:
        enqueue_task("celery_tasks.tasks.verification_tasks.run_verification_job", token, user_id=user_id)
    except Exception:
        with transaction_scope() as db:
            job = db.scalar(select(Job).where(Job.token == token))
            job.status = "error"
            job.error = "Could not queue verification. Retry from the browser."
            for item in db.scalars(select(JobItem).where(JobItem.job_id == job.id)):
                item.state = "error"
                item.finished_at = utcnow()
                item.detail = json.dumps({**_detail(item), "message": job.error})
        raise VerificationError("Could not queue verification. Retry from the browser.", status=503) from None
    return get_job(token, user_id=user_id)


def process_job(token: str) -> None:
    with transaction_scope() as db:
        job = db.scalar(select(Job).options(selectinload(Job.items)).where(Job.token == token, Job.upload_type == JOB_TYPE).with_for_update())
        if job is None or job.status not in ACTIVE:
            return
        job.status = "processing"
        item_ids = [item.id for item in sorted(job.items, key=lambda item: item.id) if item.state in ACTIVE]
        actor_id, project_id = job.uploader_user_id, job.project_id
    for item_id in item_ids:
        with transaction_scope() as db:
            item = db.get(JobItem, item_id, with_for_update=True)
            if item.state not in ACTIVE:
                continue
            item.state = "processing"
            item.started_at = item.started_at or utcnow()
        try:
            with transaction_scope() as db:
                item = db.get(JobItem, item_id, with_for_update=True)
                if item.state not in ACTIVE:
                    continue
                user = db.get(User, actor_id)
                _authorize(db, user, project_id)
                # Enforce original project lineage as well as the actor's current scope.
                encounter = db.get(PatientEncounters, item.source_id)
                if encounter is None or encounter.project_id != project_id or encounter.uuid != item.source_uuid:
                    raise VerificationError("EncounterSet is no longer in the selected project.", status=403)
                result = finalize(db, user=user, encounter_uuid=item.source_uuid, review_all=True, suppress_inference=True)
                item.state = "ok"
                item.finished_at = utcnow()
                item.detail = json.dumps({**_detail(item), "outcome": result.state, "created_tasks": result.created_tasks, "sampling": [row.to_dict() for row in result.sampling]})
                job = db.get(Job, item.job_id)
                job.updated_at = utcnow()
        except Exception as error:
            message = str(error) if isinstance(error, VerificationError) else "Verification failed unexpectedly. Contact an administrator with the job token."
            logger.error("Bulk verification failed job=%s item=%s error=%s", sanitize_log_value(token), item_id, sanitize_log_value(type(error).__name__))
            with transaction_scope() as db:
                item = db.get(JobItem, item_id, with_for_update=True)
                item.state = "error"
                item.finished_at = utcnow()
                item.detail = json.dumps({**_detail(item), "message": message})
                db.get(Job, item.job_id).updated_at = utcnow()
    with transaction_scope() as db:
        job = db.scalar(select(Job).options(selectinload(Job.items)).where(Job.token == token).with_for_update())
        failed = sum(item.state == "error" for item in job.items)
        pending = any(item.state in ACTIVE for item in job.items)
        job.status = "processing" if pending else "done" if not failed else "error" if failed == len(job.items) else "partial_error"
        job.error = f"{failed} EncounterSet(s) need attention." if failed else None
