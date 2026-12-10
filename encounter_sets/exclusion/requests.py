"""Grader-raised requests to exclude the EncounterSet behind a grading set.

Graders only ever see their grading set (package); they never learn the
encounter's identity. Reviewers (admin, data manager, project PI, project
admin, within scope) see requests at the EncounterSet level and approve
(running the normal exclusion archive) or decline.

While a request is pending the encounter's packages are paused: the grading
queues and direct package acquisition skip them. Declining un-pauses them.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime


from sqlalchemy import exists, literal, or_, select
from sqlalchemy.orm import Session

from auth.utils import utcnow
from models import EncounterSetGradingPackage, Notification, NotificationType, PatientEncounters, Role, User, user_lab_units

from .errors import ExclusionConflict, ExclusionNotFound, ExclusionValidationError
from .models import EncounterExclusion, EncounterExclusionRequest
from .service import (
    EXCLUDE_PROJECT_ROLES,
    REASON_MAX_LENGTH,
    _iso,
    _scoped,
    _usernames,
    exclude_encounter,
)
from services.uploads.access import encounter_columns

NOTE_MAX_LENGTH = 2000
REVIEW_PAGE_PATH = "/verify_encounter_set/exclusions"


@dataclass(frozen=True)
class GraderExclusionRequestDTO:
    """What the requesting grader sees: nothing about the encounter itself."""

    uuid: str
    status: str
    requested_at: str
    already_pending: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ExclusionRequestDTO:
    uuid: str
    status: str
    encounter_id: int
    encounter_uuid: str
    package_id: int | None
    project_id: int | None
    lab_unit_id: int | None
    role_slot: str | None
    reason: str
    requested_by: str | None
    requested_at: str
    reviewed_by: str | None
    reviewed_at: str | None
    review_note: str | None
    exclusion_uuid: str | None

    def to_dict(self) -> dict:
        return asdict(self)


def pending_request_exists_clause(encounter_id_column):
    """SQL predicate: this encounter has a pending exclusion request."""
    # Correlate everything except the request table, so the predicate also works
    # inside the queue's nested EXISTS subqueries.
    return exists(
        select(literal(1))
        .select_from(EncounterExclusionRequest)
        .where(
            EncounterExclusionRequest.patient_encounter_id == encounter_id_column,
            EncounterExclusionRequest.status == "pending",
        )
        .correlate_except(EncounterExclusionRequest)
    )


def package_is_paused(db: Session, package: EncounterSetGradingPackage) -> bool:
    return db.execute(
        select(pending_request_exists_clause(package.patient_encounter_id))
    ).scalar()


def _clean(value: str | None, *, required: bool, label: str, limit: int) -> str | None:
    text_value = (value or "").strip()
    if required and not text_value:
        raise ExclusionValidationError(f"{label} is required.")
    if len(text_value) > limit:
        raise ExclusionValidationError(f"{label} must be at most {limit} characters.")
    return text_value or None


def _to_dto(row: EncounterExclusionRequest, names: dict[int, str], exclusion_uuids: dict[int, str]) -> ExclusionRequestDTO:
    return ExclusionRequestDTO(
        uuid=row.uuid,
        status=row.status,
        encounter_id=row.patient_encounter_id,
        encounter_uuid=row.encounter_uuid,
        package_id=row.encounter_set_package_id,
        project_id=row.project_id,
        lab_unit_id=row.lab_unit_id,
        role_slot=row.role_slot,
        reason=row.reason,
        requested_by=names.get(row.requested_by_user_id),
        requested_at=_iso(row.requested_at),
        reviewed_by=names.get(row.reviewed_by_user_id),
        reviewed_at=_iso(row.reviewed_at),
        review_note=row.review_note,
        exclusion_uuid=exclusion_uuids.get(row.exclusion_id),
    )


def _dtos(db: Session, rows) -> tuple[ExclusionRequestDTO, ...]:
    names = _usernames(db, {r.requested_by_user_id for r in rows} | {r.reviewed_by_user_id for r in rows})
    exclusion_ids = {r.exclusion_id for r in rows if r.exclusion_id}
    exclusion_uuids = dict(
        db.execute(select(EncounterExclusion.id, EncounterExclusion.uuid).where(EncounterExclusion.id.in_(exclusion_ids))).all()
    ) if exclusion_ids else {}
    return tuple(_to_dto(row, names, exclusion_uuids) for row in rows)


# --- notifications -----------------------------------------------------------

def _notify(db: Session, user_ids, *, title: str, message: str, sender_user_id: int | None,
            notification_type: NotificationType = NotificationType.INFO) -> list[int]:
    from utils.notifications import prepare_notification_payload

    clean_title, clean_message = prepare_notification_payload(title, message)
    recipients = sorted({uid for uid in user_ids if uid})
    for user_id in recipients:
        db.add(Notification(
            title=clean_title,
            message=clean_message,
            notification_type=notification_type.value,
            recipient_user_id=user_id,
            sender_user_id=sender_user_id,
        ))
    db.flush()
    return recipients


def clear_notification_caches(user_ids) -> None:
    from utils.notifications import clear_unread_notifications_cache

    for user_id in user_ids:
        try:
            clear_unread_notifications_cache(user_id)
        except Exception:  # cache outages must not fail the request
            pass


def reviewer_user_ids(db: Session, encounter: PatientEncounters) -> list[int]:
    """Active users who may review this encounter's exclusion, admins only as fallback."""
    from data_authorization.models import PROJECT_SCOPE, ProjectRoleGrant

    candidates: set[int] = set()
    if encounter.project_id is not None:
        candidates |= set(db.scalars(
            select(ProjectRoleGrant.user_id)
            .join(Role, Role.id == ProjectRoleGrant.role_id)
            .where(
                ProjectRoleGrant.active.is_(True),
                ProjectRoleGrant.project_id == encounter.project_id,
                Role.name.in_(sorted(EXCLUDE_PROJECT_ROLES)),
                or_(ProjectRoleGrant.scope_type == PROJECT_SCOPE, ProjectRoleGrant.lab_unit_id == encounter.lab_unit_id),
            )
        ))
    candidates |= set(db.scalars(
        select(user_lab_units.c.user_id)
        .join(User, User.id == user_lab_units.c.user_id)
        .where(user_lab_units.c.lab_unit_id == encounter.lab_unit_id, User.roles.any(Role.name == "data_manager"))
    ))
    users = db.scalars(select(User).where(User.id.in_(candidates), User.is_active.is_(True))).all() if candidates else []
    query_columns = encounter_columns(PatientEncounters)
    allowed = [
        user.id for user in users
        if db.execute(_scoped(select(PatientEncounters.id).where(PatientEncounters.id == encounter.id), db, user, query_columns)).first()
    ]
    if allowed:
        return allowed
    return list(db.scalars(
        select(User.id).where(User.is_active.is_(True), User.roles.any(Role.name == "admin"))
    ))


# --- grader side ---------------------------------------------------------------

def request_exclusion_from_workbench(
    db: Session,
    *,
    session_uuid: str,
    user_id: int,
    raw_token: str,
    token_generation: int,
    reason: str | None,
) -> tuple[GraderExclusionRequestDTO, list[int]]:
    """Flag the grading set in this workbench session and release the session.

    Returns the grader-facing DTO and the notified user ids (for cache clearing
    after commit).
    """
    from grading.workbench.models import GradingWorkbenchSession
    from grading.workbench.service import release_workbench

    reason_text = _clean(reason, required=True, label="Reason", limit=REASON_MAX_LENGTH)
    session = db.execute(
        select(GradingWorkbenchSession).where(
            GradingWorkbenchSession.uuid == session_uuid,
            GradingWorkbenchSession.user_id == user_id,
        )
    ).scalar_one_or_none()
    if session is None or session.status != "active":
        raise ExclusionNotFound("This grading session is not active.")
    if session.workflow != "package" or session.encounter_set_package_id is None:
        raise ExclusionValidationError("Only grading sets can be flagged for exclusion.")
    package = db.get(EncounterSetGradingPackage, session.encounter_set_package_id)
    if package is None:
        raise ExclusionNotFound("This grading set no longer exists.")
    encounter = db.execute(
        select(PatientEncounters).where(PatientEncounters.id == package.patient_encounter_id).with_for_update()
    ).scalar_one()
    role_slot = session.role_slot

    # Validates the token and ends the lease; raises (rolling back) if stale.
    release_workbench(
        db,
        session_uuid=session_uuid,
        user_id=user_id,
        raw_token=raw_token,
        token_generation=token_generation,
        reason="exclusion_requested",
    )

    existing = db.execute(
        select(EncounterExclusionRequest).where(
            EncounterExclusionRequest.patient_encounter_id == encounter.id,
            EncounterExclusionRequest.status == "pending",
        )
    ).scalar_one_or_none()
    if existing is not None:
        return GraderExclusionRequestDTO(existing.uuid, existing.status, _iso(existing.requested_at), True), []

    row = EncounterExclusionRequest(
        patient_encounter_id=encounter.id,
        encounter_uuid=encounter.uuid,
        encounter_set_package_id=package.id,
        package_uuid=package.uuid,
        project_id=encounter.project_id,
        lab_unit_id=encounter.lab_unit_id,
        role_slot=role_slot,
        reason=reason_text,
        status="pending",
        requested_by_user_id=user_id,
        requested_at=utcnow(),
    )
    db.add(row)
    db.flush()
    requests_url = REVIEW_PAGE_PATH
    notified = _notify(
        db,
        reviewer_user_ids(db, encounter),
        title="EncounterSet exclusion requested",
        message=(
            f"A grader asked to exclude EncounterSet {encounter.id} from grading. "
            f"Reason: {reason_text}. Review it at {requests_url}"
        ),
        sender_user_id=user_id,
        notification_type=NotificationType.WARNING,
    )
    return GraderExclusionRequestDTO(row.uuid, row.status, _iso(row.requested_at), False), notified


# --- reviewer side -------------------------------------------------------------

def _load_request(db: Session, user, request_uuid: str) -> EncounterExclusionRequest:
    query = select(EncounterExclusionRequest).where(EncounterExclusionRequest.uuid == request_uuid).with_for_update()
    row = db.execute(_scoped(query, db, user, encounter_columns(EncounterExclusionRequest))).scalar_one_or_none()
    if row is None:
        raise ExclusionNotFound("Exclusion request not found.")
    if row.status != "pending":
        raise ExclusionConflict(f"This request was already {row.status}.")
    return row


def list_requests(db: Session, *, user, status: str | None = "pending", limit: int = 200) -> tuple[ExclusionRequestDTO, ...]:
    query = select(EncounterExclusionRequest).order_by(EncounterExclusionRequest.requested_at.desc()).limit(max(1, min(limit, 500)))
    if status:
        if status not in {"pending", "approved", "declined"}:
            raise ExclusionValidationError("status must be pending, approved or declined.")
        query = query.where(EncounterExclusionRequest.status == status)
    rows = db.execute(_scoped(query, db, user, encounter_columns(EncounterExclusionRequest))).scalars().all()
    return _dtos(db, rows)


def approve_request(db: Session, *, user, request_uuid: str, note: str | None = None) -> tuple[ExclusionRequestDTO, list[int]]:
    row = _load_request(db, user, request_uuid)
    note_text = _clean(note, required=False, label="Note", limit=NOTE_MAX_LENGTH)
    reason = f"Grader request: {row.reason}" + (f" | Reviewer: {note_text}" if note_text else "")
    # exclude_encounter marks this pending request approved and links the exclusion.
    exclude_encounter(db, user=user, encounter_uuid=row.encounter_uuid, reason=reason[:REASON_MAX_LENGTH])
    db.refresh(row)
    row.review_note = note_text
    notified = _notify(
        db,
        [row.requested_by_user_id],
        title="Exclusion request approved",
        message="A grading set you flagged for exclusion was reviewed and removed from grading.",
        sender_user_id=user.id,
    )
    db.flush()
    return _dtos(db, [row])[0], notified


def decline_request(db: Session, *, user, request_uuid: str, note: str | None) -> tuple[ExclusionRequestDTO, list[int]]:
    row = _load_request(db, user, request_uuid)
    row.review_note = _clean(note, required=True, label="A note explaining the decision", limit=NOTE_MAX_LENGTH)
    row.status = "declined"
    row.reviewed_by_user_id = user.id
    row.reviewed_at = utcnow()
    notified = _notify(
        db,
        [row.requested_by_user_id],
        title="Exclusion request declined",
        message=f"A grading set you flagged for exclusion will stay in grading. Reviewer note: {row.review_note}",
        sender_user_id=user.id,
    )
    db.flush()
    return _dtos(db, [row])[0], notified


def resolve_pending_on_exclusion(db: Session, *, encounter_id: int, exclusion_id: int, user_id: int, now: datetime) -> None:
    """Called by exclude_encounter: any pending request is satisfied by the exclusion."""
    for row in db.scalars(
        select(EncounterExclusionRequest).where(
            EncounterExclusionRequest.patient_encounter_id == encounter_id,
            EncounterExclusionRequest.status == "pending",
        )
    ):
        row.status = "approved"
        row.reviewed_by_user_id = user_id
        row.reviewed_at = now
        row.exclusion_id = exclusion_id
