"""Exclude a whole EncounterSet from the live system, at any grading stage.

Exclusion moves the encounter and everything hanging off it (images,
attachments, packages, tasks, grades, consensus, annotations, submission
history, AI results) into the exclusion archive, and moves its files into a
quarantine folder. Nothing outside the archive needs to know about excluded
encounters: queues, dashboards, exports and materialized views simply stop
seeing the rows (the views on their next scheduled refresh).

Source records (Remidio exams, IITK sessions) are tombstoned so the importers
do not bring the encounter back. Restore re-inserts the archived rows with
their original ids, reconnects links and moves the files back.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from auth.utils import utcnow
from authz import access_context, role_scoped_rows
from models import PatientEncounters, User
from services.uploads.access import encounter_columns

from . import archive, files
from .errors import ExclusionConflict, ExclusionNotFound, ExclusionValidationError
from .models import EncounterExclusion, EncounterExclusionRow, EncounterExclusionTombstone

EXCLUDE_LAB_ROLES = frozenset({"data_manager"})
EXCLUDE_PROJECT_ROLES = frozenset({"project_pi", "project_admin", "data_manager"})
REASON_MAX_LENGTH = 2000

REMIDIO_EXAM = "remidio_exam"
IITK_SESSION = "iitk_session"


@dataclass(frozen=True)
class EncounterExclusionDTO:
    uuid: str
    status: str
    original_encounter_id: int
    original_encounter_uuid: str | None
    project_id: int | None
    lab_unit_id: int | None
    reason: str
    excluded_by: str | None
    excluded_at: str
    restored_by: str | None
    restored_at: str | None
    row_counts: dict[str, int]
    files_moved: int

    def to_dict(self) -> dict:
        return asdict(self)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _usernames(db: Session, ids: set[int]) -> dict[int, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return dict(db.execute(select(User.id, User.username).where(User.id.in_(ids))).all())


def _to_dto(db: Session, row: EncounterExclusion, names: dict[int, str] | None = None) -> EncounterExclusionDTO:
    names = names if names is not None else _usernames(db, {row.excluded_by_user_id, row.restored_by_user_id})
    return EncounterExclusionDTO(
        uuid=row.uuid,
        status=row.status,
        original_encounter_id=row.original_encounter_id,
        original_encounter_uuid=row.original_encounter_uuid,
        project_id=row.project_id,
        lab_unit_id=row.lab_unit_id,
        reason=row.reason,
        excluded_by=names.get(row.excluded_by_user_id),
        excluded_at=_iso(row.excluded_at),
        restored_by=names.get(row.restored_by_user_id),
        restored_at=_iso(row.restored_at),
        row_counts=dict(row.row_counts_json or {}),
        files_moved=len(row.file_moves_json or []),
    )


def _scoped(query, db: Session, user, columns):
    return role_scoped_rows(
        query,
        access_context(db, user),
        columns,
        lab_roles=EXCLUDE_LAB_ROLES,
        project_roles=EXCLUDE_PROJECT_ROLES,
        allow_admin=True,
    )


def can_exclude_encounter(db: Session, *, user, encounter: PatientEncounters) -> bool:
    return encounter.is_set_based and can_review_exclusion_encounter(db, user=user, encounter_id=encounter.id)


def can_review_exclusion_encounter(db: Session, *, user, encounter_id: int) -> bool:
    query = _scoped(
        select(PatientEncounters.id).where(
            PatientEncounters.id == encounter_id, PatientEncounters.is_set_based.is_(True),
        ),
        db, user, encounter_columns(PatientEncounters),
    )
    return db.execute(query).first() is not None


def _validate_reason(reason: str | None) -> str:
    value = (reason or "").strip()
    if not value:
        raise ExclusionValidationError("A reason is required to exclude an encounter set.")
    if len(value) > REASON_MAX_LENGTH:
        raise ExclusionValidationError(f"Reason must be at most {REASON_MAX_LENGTH} characters.")
    return value


def _invalidate_sessions(db: Session, plan: archive.ArchivePlan, now: datetime) -> None:
    from grading.workbench.models import GradingWorkbenchSession, GradingWorkbenchSessionTarget

    task_ids = sorted(plan.tree_ids.get("grading_tasks", set()))
    package_ids = sorted(plan.tree_ids.get("encounter_set_grading_packages", set()))
    if not task_ids and not package_ids:
        return
    session_ids = select(GradingWorkbenchSessionTarget.session_id).where(
        GradingWorkbenchSessionTarget.task_id.in_(task_ids or [-1])
    )
    db.execute(
        update(GradingWorkbenchSession)
        .where(
            GradingWorkbenchSession.status == "active",
            (GradingWorkbenchSession.id.in_(session_ids))
            | (GradingWorkbenchSession.encounter_set_package_id.in_(package_ids or [-1])),
        )
        .values(status="invalidated", invalidated_at=now, close_reason="encounter_excluded")
        .execution_options(synchronize_session=False)
    )


def _source_tombstones(plan: archive.ArchivePlan, snapshots: dict) -> set[tuple[str, str]]:
    refs: set[tuple[str, str]] = set()
    for table, column, row_id, _value in plan.links:
        if table == "remidio_exams" and column == "patient_encounter_id":
            refs.add((REMIDIO_EXAM, str(row_id)))
    for _, row in snapshots.get("remidio_api_exam_encounters", []):
        refs.add((REMIDIO_EXAM, str(row["remidio_exam_id"])))
    for _, row in snapshots.get("iitk_api_session_links", []):
        refs.add((IITK_SESSION, iitk_session_ref(row["config_id"], row["source_session_id"])))
    return refs


def iitk_session_ref(config_id: int, source_session_id: str) -> str:
    return f"{int(config_id)}:{source_session_id}"


def excluded_source_refs(db: Session, source_kind: str, refs) -> set[str]:
    """Which of these source records belong to an excluded encounter."""
    refs = {str(ref) for ref in refs}
    if not refs:
        return set()
    rows = db.execute(
        select(EncounterExclusionTombstone.source_ref).where(
            EncounterExclusionTombstone.source_kind == source_kind,
            EncounterExclusionTombstone.source_ref.in_(sorted(refs)),
        )
    ).scalars()
    return set(rows)


@dataclass(frozen=True)
class ExclusionPreviewDTO:
    encounter_id: int
    encounter_uuid: str
    project_id: int | None
    lab_unit_id: int | None
    verified_status: str | None
    image_count: int
    task_states: dict[str, int]
    row_counts: dict[str, int]
    source_refs: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


def _load_encounter(db: Session, user, encounter_uuid: str, *, for_update: bool) -> PatientEncounters:
    query = select(PatientEncounters).where(PatientEncounters.uuid == encounter_uuid)
    if for_update:
        query = query.with_for_update()
    encounter = db.execute(_scoped(query, db, user, encounter_columns(PatientEncounters))).scalar_one_or_none()
    if encounter is None:
        raise ExclusionNotFound("Encounter set not found.")
    if not encounter.is_set_based:
        raise ExclusionValidationError("Only EncounterSets can be excluded.")
    return encounter


def preview_exclusion(db: Session, *, user, encounter_uuid: str) -> ExclusionPreviewDTO:
    """What an exclusion would move, without changing anything."""
    from models import GradingTask

    encounter = _load_encounter(db, user, encounter_uuid, for_update=False)
    plan = archive.plan_encounter_archive(db, encounter.id)
    task_ids = sorted(plan.tree_ids.get("grading_tasks", set()))
    states: dict[str, int] = {}
    if task_ids:
        for state, in db.execute(select(GradingTask.state).where(GradingTask.id.in_(task_ids))):
            states[state] = states.get(state, 0) + 1
    snapshots = archive.snapshot_rows(db, plan)
    return ExclusionPreviewDTO(
        encounter_id=encounter.id,
        encounter_uuid=encounter.uuid,
        project_id=encounter.project_id,
        lab_unit_id=encounter.lab_unit_id,
        verified_status=encounter.encounter_verified_status,
        image_count=len(plan.tree_ids.get("encounter_set_images", set())),
        task_states=states,
        row_counts=plan.counts(),
        source_refs=sorted(f"{kind}:{ref}" for kind, ref in _source_tombstones(plan, snapshots)),
    )


def exclude_encounter(db: Session, *, user, encounter_uuid: str, reason: str | None) -> EncounterExclusionDTO:
    reason_text = _validate_reason(reason)
    encounter = _load_encounter(db, user, encounter_uuid, for_update=True)

    now = utcnow()
    exclusion = EncounterExclusion(
        original_encounter_id=encounter.id,
        original_encounter_uuid=encounter.uuid,
        project_id=encounter.project_id,
        lab_unit_id=encounter.lab_unit_id,
        status="excluded",
        reason=reason_text,
        excluded_by_user_id=user.id,
        excluded_at=now,
        row_counts_json={},
        file_moves_json=[],
    )
    db.add(exclusion)
    db.flush()

    from .requests import resolve_pending_on_exclusion

    resolve_pending_on_exclusion(db, encounter_id=encounter.id, exclusion_id=exclusion.id, user_id=user.id, now=now)

    # Lock packages and tasks (in the order the submit path takes them) so a
    # concurrent grade submission cannot add rows after the snapshot.
    from models import EncounterSetGradingPackage, EncounterSetImage, GradingTask

    db.execute(
        select(EncounterSetGradingPackage.id)
        .where(EncounterSetGradingPackage.patient_encounter_id == encounter.id)
        .order_by(EncounterSetGradingPackage.id)
        .with_for_update()
    ).all()
    image_ids = select(EncounterSetImage.id).where(EncounterSetImage.patient_encounter_id == encounter.id)
    db.execute(
        select(GradingTask.id)
        .where(
            (GradingTask.patient_encounter_id == encounter.id)
            | (GradingTask.encounter_set_image_id.in_(image_ids))
        )
        .order_by(GradingTask.id)
        .with_for_update()
    ).all()

    plan = archive.plan_encounter_archive(db, encounter.id)
    _invalidate_sessions(db, plan, now)
    snapshots = archive.snapshot_rows(db, plan)

    ordinal_by_table = {table: index for index, table in enumerate(plan.delete_order)}
    archived = [
        EncounterExclusionRow(
            exclusion_id=exclusion.id,
            ordinal=ordinal_by_table[table],
            table_name=table,
            row_id=row_id,
            action="deleted",
            row_json=row_json,
        )
        for table, rows in snapshots.items()
        for row_id, row_json in rows
    ]
    archived += [
        EncounterExclusionRow(
            exclusion_id=exclusion.id,
            ordinal=len(plan.delete_order),
            table_name=table,
            row_id=row_id,
            action="nulled",
            column_name=column,
            row_json={"value": value},
        )
        for table, column, row_id, value in plan.links
    ]
    db.add_all(archived)
    for kind, ref in sorted(_source_tombstones(plan, snapshots)):
        db.add(EncounterExclusionTombstone(exclusion_id=exclusion.id, source_kind=kind, source_ref=ref))

    moves = files.plan_file_moves(encounter.id, exclusion.uuid, snapshots)
    exclusion.row_counts_json = plan.counts()
    exclusion.file_moves_json = moves

    db.expunge(encounter)
    db.flush()
    # Keep already-uploaded cloud objects in place (no quarantine move, no S3 delete),
    # and cancel any pending upload outbox rows for archived media records.
    from object_storage.sync_service import cancel_pending_uploads_for_row

    _table_to_ft = {
        "encounter_set_images": "encounter_set_image",
        "encounter_set_attachments": "encounter_set_attachment",
        "encounter_files": "encounter_file",
        "encounter_file_pdfs": "encounter_file_pdf",
        "diabetic_retinopathy_reports": "dr_report",
        "glaucoma_reports": "glaucoma_report",
        "amd_reports": "amd_report",
    }
    for tbl, ft in _table_to_ft.items():
        for row_id, _ in snapshots.get(tbl, ()):
            cancel_pending_uploads_for_row(db, ft, int(row_id), reason="encounter_set_excluded")

    archive.delete_tree(db, plan)
    db.flush()
    # Files move last: if anything above failed, nothing on disk has changed.
    files.apply_moves(moves)
    return _to_dto(db, exclusion)


def _load_exclusion(db: Session, user, exclusion_uuid: str, *, for_update: bool = False) -> EncounterExclusion:
    query = select(EncounterExclusion).where(EncounterExclusion.uuid == exclusion_uuid)
    if for_update:
        query = query.with_for_update()
    row = db.execute(_scoped(query, db, user, encounter_columns(EncounterExclusion))).scalar_one_or_none()
    if row is None:
        raise ExclusionNotFound("Exclusion not found.")
    return row


def restore_exclusion(db: Session, *, user, exclusion_uuid: str) -> EncounterExclusionDTO:
    exclusion = _load_exclusion(db, user, exclusion_uuid, for_update=True)
    if exclusion.status != "excluded":
        raise ExclusionConflict("This encounter set has already been restored.")
    if db.get(PatientEncounters, exclusion.original_encounter_id) is not None:
        raise ExclusionConflict("An encounter with the original id already exists; cannot restore.")

    rows = db.execute(
        select(EncounterExclusionRow.table_name, EncounterExclusionRow.ordinal)
        .where(EncounterExclusionRow.exclusion_id == exclusion.id, EncounterExclusionRow.action == "deleted")
        .distinct()
    ).all()
    parent_first = [table for table, _ in sorted(rows, key=lambda item: item[1], reverse=True)]
    archive.reinsert_rows(db, exclusion.id, parent_first)
    links = db.execute(
        select(EncounterExclusionRow)
        .where(EncounterExclusionRow.exclusion_id == exclusion.id, EncounterExclusionRow.action == "nulled")
    ).scalars().all()
    for link in links:
        archive.relink_row(db, link.table_name, link.column_name, link.row_id, int(link.row_json["value"]))

    db.execute(delete(EncounterExclusionTombstone).where(EncounterExclusionTombstone.exclusion_id == exclusion.id))
    exclusion.status = "restored"
    exclusion.restored_by_user_id = user.id
    exclusion.restored_at = utcnow()
    db.flush()
    files.apply_moves(list(exclusion.file_moves_json or []), reverse=True)
    # Re-enqueue any unsynced variants after restoring local files; already-synced
    # cloud objects retained in place stay valid immediately.
    from encounter_sets.models import EncounterSetAttachment
    from models import EncounterSetImage
    from object_storage.sync_service import enqueue_sync

    for img in db.scalars(
        select(EncounterSetImage).where(EncounterSetImage.patient_encounter_id == exclusion.original_encounter_id)
    ):
        if not img.s3_object_key:
            enqueue_sync(db, img, "original")
        if img.edited_filename and not img.s3_object_key_edited:
            enqueue_sync(db, img, "edited")
        if img.thumbnail_filename:
            if img.edited_filename and not img.s3_object_key_edited_thumbnail:
                enqueue_sync(db, img, "edited_thumbnail")
            elif not img.edited_filename and not img.s3_object_key_thumbnail:
                enqueue_sync(db, img, "thumbnail")
    for att in db.scalars(
        select(EncounterSetAttachment).where(
            EncounterSetAttachment.patient_encounter_id == exclusion.original_encounter_id
        )
    ):
        if not att.s3_object_key:
            enqueue_sync(db, att, "original")
    return _to_dto(db, exclusion)


def get_exclusion(db: Session, *, user, exclusion_uuid: str) -> EncounterExclusionDTO:
    return _to_dto(db, _load_exclusion(db, user, exclusion_uuid))


def list_exclusions(db: Session, *, user, status: str | None = None, limit: int = 200) -> tuple[EncounterExclusionDTO, ...]:
    query = select(EncounterExclusion).order_by(EncounterExclusion.excluded_at.desc()).limit(max(1, min(limit, 500)))
    if status:
        if status not in {"excluded", "restored"}:
            raise ExclusionValidationError("status must be 'excluded' or 'restored'.")
        query = query.where(EncounterExclusion.status == status)
    rows = db.execute(_scoped(query, db, user, encounter_columns(EncounterExclusion))).scalars().all()
    names = _usernames(db, {r.excluded_by_user_id for r in rows} | {r.restored_by_user_id for r in rows})
    return tuple(_to_dto(db, row, names) for row in rows)
