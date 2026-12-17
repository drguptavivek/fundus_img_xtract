"""Database writes for Remidio integration entities."""

from __future__ import annotations

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from auth.utils import utcnow
from models import PatientEncounters, RemidioExam, RemidioImage, RemidioReport, RemidioSite, SensitiveOperationAudit

from .mapper import map_exam_payload
from .models import RemidioApiExamEncounter
from .schemas import RemidioExamPayload, UpsertSummary


def align_saved_encounter_names(db: Session, *, apply: bool = False) -> int:
    """Replace generated Remidio names with the patient name already saved in JSON."""
    saved_name = func.nullif(func.btrim(PatientEncounters.metadata_json["patient"]["patient_name"].astext), "")
    routed = select(RemidioApiExamEncounter.id).where(
        RemidioApiExamEncounter.patient_encounter_id == PatientEncounters.id,
    ).exists()
    legacy = select(RemidioExam.id).where(
        RemidioExam.patient_encounter_id == PatientEncounters.id,
    ).exists()
    candidates = (
        or_(routed, legacy),
        PatientEncounters.name.startswith("Remidio Patient "),
        saved_name.is_not(None),
        PatientEncounters.name != saved_name,
    )
    if not apply:
        return db.scalar(select(func.count()).select_from(PatientEncounters).where(*candidates))
    changed_ids = db.scalars(
        update(PatientEncounters)
        .where(*candidates)
        .values(name=saved_name)
        .returning(PatientEncounters.id)
        .execution_options(synchronize_session="fetch")
    )
    return len(changed_ids.all())


def upsert_sites(db: Session, *, connection_id: int, sites: list[dict]) -> list[RemidioSite]:
    rows: list[RemidioSite] = []
    for site_payload in sites:
        row = (
            db.query(RemidioSite)
            .filter(
                RemidioSite.remidio_connection_id == connection_id,
                RemidioSite.remidio_site_id == site_payload["remidio_site_id"],
            )
            .one_or_none()
        )
        if row is None:
            row = RemidioSite(
                remidio_connection_id=connection_id,
                remidio_site_id=site_payload["remidio_site_id"],
            )
            db.add(row)
        row.site_name = site_payload.get("site_name")
        row.site_domain = site_payload.get("site_domain")
        row.raw_json = site_payload.get("raw_json")
        row.active = True
        row.updated_at = utcnow()
        rows.append(row)
    db.flush()
    return rows


def upsert_exam_payloads(
    db: Session,
    *,
    connection_id: int,
    payloads: list[RemidioExamPayload],
    encounter_id: int | None = None,
    actor_user_id: int | None = None,
) -> UpsertSummary:
    summary = _MutableSummary(exams_seen=len(payloads))
    site_cache = _site_cache(db, connection_id)

    # Keep lock acquisition deterministic when a response contains several exams.
    for payload in sorted(payloads, key=lambda item: item.remidio_exam_id):
        # A SELECT followed by INSERT races with other routing profiles pulling
        # the same connection/site. PostgreSQL waits for the competing insert;
        # the following SELECT then sees and locks its committed row.
        created_id = db.execute(
            insert(RemidioExam)
            .values(
                remidio_connection_id=connection_id,
                remidio_exam_id=payload.remidio_exam_id,
                pull_source=payload.pull_source,
            )
            .on_conflict_do_nothing(constraint="uq_remidio_exam_connection_exam_id")
            .returning(RemidioExam.id)
        ).scalar_one_or_none()
        exam = (
            db.query(RemidioExam)
            .filter(
                RemidioExam.remidio_connection_id == connection_id,
                RemidioExam.remidio_exam_id == payload.remidio_exam_id,
            )
            .with_for_update(of=RemidioExam)
            .populate_existing()
            .one()
        )
        # Hold the parent lock through child writes until the caller commits.
        # This also serializes image/report query-then-insert operations.
        if created_id is not None:
            summary.exams_created += 1
        else:
            summary.exams_updated += 1

        exam.remidio_site_id = _resolve_site_id(site_cache, payload)
        # Never blank a populated identifier. Not every pull source carries one -
        # getPatientWithLastExam responses omit it entirely - and an unconditional
        # assignment lets a single-patient re-pull erase what a date pull had
        # already established.
        if payload.site_custom_identifier:
            exam.site_custom_identifier = payload.site_custom_identifier
        if payload.remidio_numeric_site_id:
            exam.remidio_numeric_site_id = payload.remidio_numeric_site_id
        exam.pull_source = payload.pull_source
        exam.remidio_patient_id = payload.remidio_patient_id
        mrn = (payload.remidio_patient_mrn or "").strip()
        if mrn:
            exam.remidio_patient_mrn = mrn
            if created_id is None:
                encounter_ids = {encounter_id} if encounter_id is not None else None
                _sync_linked_encounter_mrn(
                    db, exam, mrn, encounter_ids=encounter_ids, actor_user_id=actor_user_id,
                    pull_source=payload.pull_source,
                )
        exam.exam_local_id = payload.exam_local_id
        exam.exam_custom_id = payload.exam_custom_id
        exam.device_types = payload.device_types
        exam.exam_state = payload.exam_state
        exam.exam_date_ms = payload.exam_date_ms
        exam.exam_date = payload.exam_date
        exam.raw_json = payload.raw_json
        exam.pulled_at = utcnow()
        exam.updated_at = utcnow()
        db.flush()

        _upsert_exam_assets(db, exam, payload, summary)

    db.flush()
    return summary.to_immutable()


def _upsert_exam_assets(
    db: Session, exam: RemidioExam, payload: RemidioExamPayload, summary: _MutableSummary,
) -> None:
    for image_payload in payload.images:
        summary.images_seen += 1
        image = (
            db.query(RemidioImage)
            .filter(
                RemidioImage.remidio_exam_id == exam.id,
                RemidioImage.remidio_image_id == image_payload.remidio_image_id,
            )
            .one_or_none()
        )
        if image is None:
            summary.images_created += 1
            image = RemidioImage(
                remidio_exam_id=exam.id,
                remidio_image_id=image_payload.remidio_image_id,
            )
            db.add(image)
        else:
            summary.images_updated += 1
        image.device_type = image_payload.device_type
        image.image_bucket = image_payload.image_bucket
        image.image_variant = image_payload.image_variant
        image.laterality = image_payload.laterality
        image.field = image_payload.field
        image.quality = image_payload.quality
        image.width = image_payload.width
        image.height = image_payload.height
        image.remidio_path = image_payload.remidio_path
        image.remidio_thumbnail_path = image_payload.remidio_thumbnail_path
        image.raw_json = image_payload.raw_json
        image.updated_at = utcnow()

    for report_payload in payload.reports:
        summary.reports_seen += 1
        report = (
            db.query(RemidioReport)
            .filter(
                RemidioReport.remidio_exam_id == exam.id,
                RemidioReport.remidio_report_id == report_payload.remidio_report_id,
                RemidioReport.report_type == report_payload.report_type,
            )
            .one_or_none()
        )
        if report is None:
            summary.reports_created += 1
            report = RemidioReport(
                remidio_exam_id=exam.id,
                remidio_report_id=report_payload.remidio_report_id,
                report_type=report_payload.report_type,
            )
            db.add(report)
        else:
            summary.reports_updated += 1
        report.report_local_id = report_payload.report_local_id
        report.generated_date_ms = report_payload.generated_date_ms
        report.generated_at = report_payload.generated_at
        report.remidio_path = report_payload.remidio_path
        report.raw_json = report_payload.raw_json
        report.updated_at = utcnow()


def reconcile_existing_exams(
    db: Session,
    *,
    connection_id: int,
    binding_ids: list[int],
    payloads: list[RemidioExamPayload],
    actor_user_id: int | None,
    dry_run: bool,
    update_metadata: bool,
    update_files: bool,
) -> tuple[dict[str, int], dict[int, set[int]], set[int]]:
    by_exam_id = {payload.remidio_exam_id: payload for payload in payloads}
    statement = (
        select(RemidioExam, RemidioApiExamEncounter.patient_encounter_id, RemidioApiExamEncounter.remidio_api_binding_id)
        .join(RemidioApiExamEncounter, RemidioApiExamEncounter.remidio_exam_id == RemidioExam.id)
        .where(
            RemidioExam.remidio_connection_id == connection_id,
            RemidioExam.remidio_exam_id.in_(by_exam_id),
            RemidioApiExamEncounter.remidio_api_binding_id.in_(binding_ids),
        )
        .order_by(RemidioExam.remidio_exam_id, RemidioApiExamEncounter.patient_encounter_id)
        .execution_options(populate_existing=True)
    )
    if not dry_run:
        statement = statement.with_for_update(of=RemidioExam)
    encounters_by_exam: dict[RemidioExam, set[int]] = {}
    routes_by_exam: dict[int, set[int]] = {}
    for exam, encounter_id, binding_id in db.execute(statement):
        encounters_by_exam.setdefault(exam, set()).add(encounter_id)
        routes_by_exam.setdefault(exam.id, set()).add(binding_id)

    assets = _MutableSummary(exams_seen=len(by_exam_id))
    mrns_updated: set[int] = set()
    tabular_updated: set[int] = set()
    for exam, encounter_ids in encounters_by_exam.items():
        payload = by_exam_id[exam.remidio_exam_id]
        if update_files:
            if dry_run:
                assets.images_seen += len(payload.images)
                assets.reports_seen += len(payload.reports)
            else:
                _upsert_exam_assets(db, exam, payload, assets)
        if not update_metadata:
            continue
        mrn = (payload.remidio_patient_mrn or "").strip()
        if mrn:
            if not dry_run:
                exam.remidio_patient_mrn = mrn
            mrns_updated.update(_sync_linked_encounter_mrn(
                db, exam, mrn, encounter_ids=encounter_ids, actor_user_id=actor_user_id,
                pull_source=payload.pull_source, dry_run=dry_run,
            ))
        if not dry_run:
            tabular_updated.update(refresh_linked_tabular_data(db, payload, encounter_ids))
    summary = assets.to_immutable().as_dict()
    summary["linked_exams_matched"] = len(encounters_by_exam)
    if update_metadata:
        summary["mrns_changed"] = len(mrns_updated)
        if not dry_run:
            summary["metadata_updated"] = len(tabular_updated)
    db.flush()
    return summary, routes_by_exam, mrns_updated | tabular_updated


def refresh_linked_tabular_data(db: Session, payload: RemidioExamPayload, encounter_ids: set[int]) -> set[int]:
    mapped = map_exam_payload(payload.raw_json, site_custom_identifier=payload.site_custom_identifier)
    patient_fields = {
        key: value for key, value in mapped.patient.items()
        if key in {"patient_name", "patient_dob", "patient_age_yrs", "sex"}
    }
    exam_fields = {
        key: value for key, value in mapped.encounter.items()
        if key in {"exam_code", "remidio_exam_report_datetime", "exam_state", "medical_history"}
    }
    db.flush()
    encounters = db.scalars(
        select(PatientEncounters).where(PatientEncounters.id.in_(encounter_ids))
        .order_by(PatientEncounters.id).with_for_update(of=PatientEncounters)
        .execution_options(populate_existing=True)
    )
    changed: set[int] = set()
    for encounter in encounters:
        metadata = encounter.metadata_json or {}
        updated = dict(metadata)
        if patient_fields:
            updated["patient"] = {**(metadata.get("patient") or {}), **patient_fields}
        if exam_fields:
            updated["encounter"] = {**(metadata.get("encounter") or {}), **exam_fields}
        patient = updated.get("patient")
        saved_name = patient.get("patient_name") if isinstance(patient, dict) else None
        name = saved_name.strip() if isinstance(saved_name, str) and saved_name.strip() else encounter.name
        if updated != metadata or name != encounter.name:
            encounter.metadata_json = updated
            encounter.name = name
            changed.add(encounter.id)
    return changed


def _sync_linked_encounter_mrn(
    db: Session, exam: RemidioExam, mrn: str, *, encounter_ids: set[int] | None,
    actor_user_id: int | None, pull_source: str, dry_run: bool = False,
) -> set[int]:
    # Compare against the encounter itself: a prior pull may already have
    # corrected the staging row while leaving the linked encounter stale.
    routed_ids = select(RemidioApiExamEncounter.patient_encounter_id).where(
        RemidioApiExamEncounter.remidio_exam_id == exam.id,
    )
    patient_metadata = PatientEncounters.metadata_json["patient"]
    query = (
        db.query(PatientEncounters)
        .filter(
            or_(
                PatientEncounters.id == exam.patient_encounter_id,
                PatientEncounters.id.in_(routed_ids),
            ),
            or_(
                PatientEncounters.patient_id != mrn,
                and_(
                    func.jsonb_typeof(patient_metadata) == "object",
                    patient_metadata["hospital_UHID"].astext.is_distinct_from(mrn),
                ),
            ),
        )
    )
    if encounter_ids is not None:
        query = query.filter(PatientEncounters.id.in_(encounter_ids))
    query = query.order_by(PatientEncounters.id)
    if dry_run:
        return set(db.scalars(query.with_entities(PatientEncounters.id).statement))
    encounters = query.with_for_update(of=PatientEncounters).populate_existing().all()
    for encounter in encounters:
        old_mrn = encounter.patient_id
        changes = {"patient_id": old_mrn != mrn, "hospital_uhid": False}
        encounter.patient_id = mrn
        metadata = encounter.metadata_json or {}
        patient = metadata.get("patient")
        old_json_uhid = patient.get("hospital_UHID") if isinstance(patient, dict) else None
        if isinstance(patient, dict) and old_json_uhid != mrn:
            encounter.metadata_json = {**metadata, "patient": {**patient, "hospital_UHID": mrn}}
            changes["hospital_uhid"] = True

        audit = SensitiveOperationAudit(
            user_id=actor_user_id, operation_type="remidio_mrn_correction", status="completed",
        )
        audit.set_request_details({
            "remidio_connection_id": exam.remidio_connection_id,
            "remidio_exam_row_id": exam.id,
            "pull_source": pull_source,
        })
        audit.set_result_details({
            "patient_encounter_id": encounter.id,
            "old_mrn": old_mrn,
            "new_mrn": mrn,
            "old_json_uhid": old_json_uhid,
            "changes": changes,
        })
        db.add(audit)
    return {encounter.id for encounter in encounters}


def _site_cache(db: Session, connection_id: int) -> dict[str, int]:
    rows = db.query(RemidioSite).filter(RemidioSite.remidio_connection_id == connection_id).all()
    cache: dict[str, int] = {}
    for row in rows:
        cache[f"site_id:{row.remidio_site_id}"] = row.id
        if row.site_custom_identifier:
            cache[f"custom:{row.site_custom_identifier}"] = row.id
    return cache


def _resolve_site_id(cache: dict[str, int], payload: RemidioExamPayload) -> int | None:
    if payload.site_custom_identifier:
        site_id = cache.get(f"custom:{payload.site_custom_identifier}")
        if site_id:
            return site_id
    if payload.remidio_numeric_site_id:
        return cache.get(f"site_id:{payload.remidio_numeric_site_id}")
    return None


class _MutableSummary:
    def __init__(self, *, exams_seen: int) -> None:
        self.exams_seen = exams_seen
        self.exams_created = 0
        self.exams_updated = 0
        self.images_seen = 0
        self.images_created = 0
        self.images_updated = 0
        self.reports_seen = 0
        self.reports_created = 0
        self.reports_updated = 0

    def to_immutable(self) -> UpsertSummary:
        return UpsertSummary(
            exams_seen=self.exams_seen,
            exams_created=self.exams_created,
            exams_updated=self.exams_updated,
            images_seen=self.images_seen,
            images_created=self.images_created,
            images_updated=self.images_updated,
            reports_seen=self.reports_seen,
            reports_created=self.reports_created,
            reports_updated=self.reports_updated,
        )
