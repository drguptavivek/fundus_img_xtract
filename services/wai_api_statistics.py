"""Query helpers for unified WAI Glaucoma and MadhuNetrAI DR/DME analytics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import ceil
from typing import Any, Iterable

from sqlalchemy import Column, Integer, MetaData, Table, Text, bindparam, select, text
from sqlalchemy.orm import Session

from authz import RecordColumns, access_context, role_scoped_rows

from job_store import db_create_job
from utils.celery_helpers import enqueue_task


RESULT_TYPES = ("positive", "negative", "inconclusive")
INFERENCE_STATUSES = ("success", "partial", "failed", "running", "queued")
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
STATS_SOURCE = "wai_api_statistics_rows_v"

# The statistics source is a database view, so it has no ORM model of its own.
# This lightweight mapping exists purely so the authz predicate compiler can
# scope it exactly as it scopes a real table: the view carries project_id,
# lab_unit_id and hospital_id, which is everything the dual-branch rule needs.
# Scoping it by hand would be a second implementation of that rule, free to
# drift from the engine.
_view_metadata = MetaData()
WaiStatisticsRow = Table(
    STATS_SOURCE,
    _view_metadata,
    Column("inference_row_key", Text, primary_key=True),
    Column("project_id", Integer),
    Column("lab_unit_id", Integer),
    Column("hospital_id", Integer),
)

# Rows with no project are not one group: they are direct images or legacy ZIP
# images. ``project_id`` accepts these sentinels next to real project ids; the
# values map to the ``image_source`` of the project-less rows. ``none`` is the
# older catch-all for any project-less row (accepted, no longer listed).
NO_PROJECT_VALUE = "none"
UNASSIGNED_GROUPS = {
    "direct_image": ("Direct Image", ("direct_image",)),
    "legacy_zip": ("Legacy ZIP", ("encounter_file",)),
}


@dataclass(frozen=True)
class WaiStatsFilters:
    disease_ids: tuple[int, ...] = ()
    project_ids: tuple[int, ...] = ()
    no_project: bool = False  # any project-less row
    unassigned_sources: tuple[str, ...] = ()  # image_source of selected project-less groups
    ai_model_ids: tuple[int, ...] = ()
    result_types: tuple[str, ...] = ()
    inference_statuses: tuple[str, ...] = ()
    capture_start: date | None = None
    capture_end: date | None = None
    inference_start: date | None = None
    inference_end: date | None = None


def _clean_ints(values: Iterable[int | str | None]) -> tuple[int, ...]:
    out: list[int] = []
    for value in values:
        try:
            parsed = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if parsed > 0 and parsed not in out:
            out.append(parsed)
    return tuple(out)


def _clean_choices(values: Iterable[str | None], allowed: tuple[str, ...]) -> tuple[str, ...]:
    allowed_set = set(allowed)
    out: list[str] = []
    for value in values:
        cleaned = (value or "").strip().lower()
        if cleaned in allowed_set and cleaned not in out:
            out.append(cleaned)
    return tuple(out)


def build_filters(
    *,
    disease_ids: Iterable[int | str | None] = (),
    project_ids: Iterable[int | str | None] = (),
    ai_model_ids: Iterable[int | str | None] = (),
    result_types: Iterable[str | None] = (),
    inference_statuses: Iterable[str | None] = (),
    capture_start: date | None = None,
    capture_end: date | None = None,
    inference_start: date | None = None,
    inference_end: date | None = None,
) -> WaiStatsFilters:
    project_values = list(project_ids)
    tokens = {str(v).strip().lower() for v in project_values if v is not None}
    no_project = NO_PROJECT_VALUE in tokens
    unassigned_sources = tuple(
        source
        for key, (_label, sources) in UNASSIGNED_GROUPS.items()
        if key in tokens
        for source in sources
    )
    return WaiStatsFilters(
        disease_ids=_clean_ints(disease_ids),
        project_ids=_clean_ints(project_values),
        no_project=no_project,
        unassigned_sources=unassigned_sources,
        ai_model_ids=_clean_ints(ai_model_ids),
        result_types=_clean_choices(result_types, RESULT_TYPES),
        inference_statuses=_clean_choices(inference_statuses, INFERENCE_STATUSES),
        capture_start=capture_start,
        capture_end=capture_end,
        inference_start=inference_start,
        inference_end=inference_end,
    )


def _scope_clause(db: Session, user: Any, *, retry: bool = False) -> list[str]:
    """Compile the explicit WAI role/scope paths for the statistics view."""
    columns = RecordColumns(
        project_id=WaiStatisticsRow.c.project_id,
        hospital_id=WaiStatisticsRow.c.hospital_id,
        lab_unit_id=WaiStatisticsRow.c.lab_unit_id,
    )
    scoped = role_scoped_rows(
        select(WaiStatisticsRow.c.inference_row_key),
        access_context(db, user),
        columns,
        lab_roles=(
            {"local_admin", "data_manager", "optometrist"}
            if retry
            else {"local_admin", "data_manager", "analytics_viewer", "ophthalmologist"}
        ),
        hospital_roles={"local_admin", "data_manager"},
        project_roles=(
            {"verifier", "optometrist", "field_optometrist", "field_ophthalmologist"}
            if retry
            else {"project_pi", "site_pi", "project_admin", "optometrist"}
        ),
        allow_admin=True,
    )
    # Rendered with literal binds so the predicate can be spliced into the raw
    # SQL below without its parameter names colliding with the filter
    # parameters. Every value the compiler emits here is an integer id taken
    # from resolved grants -- lab units, hospitals, projects, the actor's own
    # id -- so nothing user-supplied reaches the string.
    #
    # Only the WHERE predicate is spliced in, applied to the view's own
    # columns. Wrapping it in ``inference_row_key IN (SELECT ... FROM view)``
    # forced a second full evaluation of the view on every query. The
    # predicate's correlated EXISTS clauses reference the view by name, so
    # they stay correlated to the outer FROM in the raw SQL.
    compiled = scoped.compile(
        db.get_bind(), compile_kwargs={"literal_binds": True}
    ).string
    marker = f"\nFROM {STATS_SOURCE} \nWHERE "
    head, sep, predicate = compiled.partition(marker)
    if not sep:
        raise RuntimeError("Unexpected scoped statistics query shape")
    return [f"({predicate})"]


def _filter_clauses(db: Session, filters: WaiStatsFilters, user: Any, params: dict[str, Any]) -> list[str]:
    clauses = ["is_latest_for_task_model IS TRUE"]
    clauses.extend(_scope_clause(db, user))

    if filters.disease_ids:
        clauses.append("disease_id IN :disease_ids")
        params["disease_ids"] = filters.disease_ids
    project_parts: list[str] = []
    if filters.project_ids:
        project_parts.append("project_id IN :project_ids")
        params["project_ids"] = filters.project_ids
    if filters.no_project:
        project_parts.append("project_id IS NULL")
    elif filters.unassigned_sources:
        project_parts.append("(project_id IS NULL AND image_source IN :unassigned_sources)")
        params["unassigned_sources"] = filters.unassigned_sources
    if project_parts:
        clauses.append(f"({' OR '.join(project_parts)})")
    if filters.ai_model_ids:
        clauses.append("ai_model_id IN :ai_model_ids")
        params["ai_model_ids"] = filters.ai_model_ids
    if filters.result_types:
        clauses.append("result_type IN :result_types")
        params["result_types"] = filters.result_types
    if filters.inference_statuses:
        clauses.append("inference_status IN :inference_statuses")
        params["inference_statuses"] = filters.inference_statuses
    if filters.capture_start:
        clauses.append("normalized_capture_date >= :capture_start")
        params["capture_start"] = filters.capture_start
    if filters.capture_end:
        clauses.append("normalized_capture_date <= :capture_end")
        params["capture_end"] = filters.capture_end
    if filters.inference_start:
        clauses.append("inference_created_at >= :inference_start")
        params["inference_start"] = filters.inference_start
    if filters.inference_end:
        clauses.append("inference_created_at < (CAST(:inference_end AS date) + INTERVAL '1 day')")
        params["inference_end"] = filters.inference_end
    return clauses


def _statement(sql: str, params: dict[str, Any]):
    stmt = text(sql)
    for key in ("disease_ids", "project_ids", "unassigned_sources", "ai_model_ids", "result_types", "inference_statuses"):
        if key in params:
            stmt = stmt.bindparams(bindparam(key, expanding=True))
    return stmt


def _where_sql(db: Session, filters: WaiStatsFilters, user: Any, params: dict[str, Any]) -> str:
    return " AND ".join(_filter_clauses(db, filters, user, params))


def get_filter_options(db: Session, user: Any) -> dict[str, Any]:
    params: dict[str, Any] = {}
    where_sql = " AND ".join(["is_latest_for_task_model IS TRUE", *_scope_clause(db, user)])
    sql = f"""
        SELECT
            COALESCE(
                JSONB_AGG(DISTINCT JSONB_BUILD_OBJECT('id', disease_id, 'label', disease_name))
                FILTER (WHERE disease_id IS NOT NULL),
                '[]'::jsonb
            ) AS diseases,
            COALESCE(
                JSONB_AGG(DISTINCT JSONB_BUILD_OBJECT('id', project_id, 'label', project_title))
                FILTER (WHERE project_id IS NOT NULL),
                '[]'::jsonb
            ) AS projects,
            COALESCE(BOOL_OR(project_id IS NULL AND image_source = 'direct_image'), FALSE) AS has_direct_image,
            COALESCE(BOOL_OR(project_id IS NULL AND image_source = 'encounter_file'), FALSE) AS has_legacy_zip,
            COALESCE(
                JSONB_AGG(DISTINCT JSONB_BUILD_OBJECT('id', ai_model_id, 'label', ai_model_name || ' ' || ai_model_version))
                FILTER (WHERE ai_model_id IS NOT NULL),
                '[]'::jsonb
            ) AS models
        FROM {STATS_SOURCE}
        WHERE {where_sql}
    """
    row = db.execute(_statement(sql, params), params).mappings().one()
    return {
        "diseases": sorted(row["diseases"] or [], key=lambda item: item["label"] or ""),
        "projects": [
            {"id": key, "label": label}
            for key, (label, _sources) in UNASSIGNED_GROUPS.items()
            if row[f"has_{key}"]
        ]
        + sorted(row["projects"] or [], key=lambda item: item["label"] or ""),
        "models": sorted(row["models"] or [], key=lambda item: item["label"] or ""),
        "result_types": list(RESULT_TYPES),
        "inference_statuses": list(INFERENCE_STATUSES),
    }


def get_summary(db: Session, user: Any, filters: WaiStatsFilters) -> dict[str, Any]:
    params: dict[str, Any] = {}
    where_sql = _where_sql(db, filters, user, params)
    sql = f"""
        SELECT
            COUNT(DISTINCT image_uuid) FILTER (WHERE image_source <> 'encounter' AND image_uuid IS NOT NULL) AS images,
            COUNT(DISTINCT normalized_patient_encounter_id) FILTER (WHERE normalized_patient_encounter_id IS NOT NULL) AS encounters,
            COUNT(DISTINCT image_uuid) FILTER (WHERE result_type = 'positive' AND image_source <> 'encounter' AND image_uuid IS NOT NULL) AS positive_images,
            COUNT(DISTINCT normalized_patient_encounter_id) FILTER (WHERE result_type = 'positive' AND normalized_patient_encounter_id IS NOT NULL) AS positive_encounters,
            COUNT(DISTINCT inference_run_key) FILTER (WHERE inference_status = 'failed') AS failed_runs,
            COUNT(*) FILTER (WHERE result_type = 'inconclusive') AS inconclusive_runs
        FROM {STATS_SOURCE}
        WHERE {where_sql}
    """
    row = db.execute(_statement(sql, params), params).mappings().one()

    monthly_sql = f"""
        SELECT
            DATE_TRUNC('month', inference_created_at)::date AS month,
            COUNT(DISTINCT image_uuid) FILTER (WHERE image_source <> 'encounter' AND image_uuid IS NOT NULL) AS images,
            COUNT(DISTINCT normalized_patient_encounter_id) FILTER (WHERE normalized_patient_encounter_id IS NOT NULL) AS encounters,
            COUNT(*) FILTER (WHERE result_type = 'positive') AS positive,
            COUNT(*) FILTER (WHERE result_type = 'negative') AS negative,
            COUNT(*) FILTER (WHERE result_type = 'inconclusive') AS inconclusive,
            COUNT(*) FILTER (WHERE inference_status = 'failed') AS failed
        FROM {STATS_SOURCE}
        WHERE {where_sql}
        GROUP BY DATE_TRUNC('month', inference_created_at)
        ORDER BY month DESC
        LIMIT 18
    """
    monthly = [dict(item) for item in db.execute(_statement(monthly_sql, params), params).mappings().all()]
    return {"cards": dict(row), "monthly": monthly}


def _pagination(total: int, page: int, page_size: int) -> dict[str, int]:
    total_pages = max(1, ceil(total / page_size))
    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }


def _normalize_page(page: int | None, page_size: int | None) -> tuple[int, int]:
    clean_page = max(1, int(page or 1))
    clean_page_size = min(MAX_PAGE_SIZE, max(1, int(page_size or DEFAULT_PAGE_SIZE)))
    return clean_page, clean_page_size


def get_image_results(db: Session, user: Any, filters: WaiStatsFilters, *, page: int | None, page_size: int | None) -> dict[str, Any]:
    clean_page, clean_page_size = _normalize_page(page, page_size)
    offset = (clean_page - 1) * clean_page_size
    params: dict[str, Any] = {"limit": clean_page_size, "offset": offset}
    where_sql = _where_sql(db, filters, user, params)
    where_sql = f"{where_sql} AND image_source <> 'encounter' AND image_uuid IS NOT NULL"

    total = db.execute(
        _statement(f"SELECT COUNT(*) FROM {STATS_SOURCE} WHERE {where_sql}", params),
        params,
    ).scalar_one()
    sql = f"""
        SELECT
            inference_run_id,
            inference_kind,
            task_id,
            task_uuid,
            disease_name,
            project_title,
            image_source,
            image_uuid,
            image_filename,
            normalized_patient_encounter_id,
            encounter_name,
            patient_identifier,
            normalized_capture_date,
            inference_created_at,
            inference_finished_at,
            ai_model_name,
            ai_model_version,
            inference_status,
            result_type,
            ai_grade_name,
            ai_probability,
            api_prediction,
            api_predicted_class,
            api_predicted_class_name,
            http_status,
            error_code,
            error_message
        FROM {STATS_SOURCE}
        WHERE {where_sql}
        ORDER BY inference_created_at DESC, inference_run_id DESC
        LIMIT :limit OFFSET :offset
    """
    rows = [dict(row) for row in db.execute(_statement(sql, params), params).mappings().all()]
    return {"rows": rows, "pagination": _pagination(int(total), clean_page, clean_page_size)}


def get_encounter_results(db: Session, user: Any, filters: WaiStatsFilters, *, page: int | None, page_size: int | None) -> dict[str, Any]:
    clean_page, clean_page_size = _normalize_page(page, page_size)
    offset = (clean_page - 1) * clean_page_size
    params: dict[str, Any] = {"limit": clean_page_size, "offset": offset}
    where_sql = _where_sql(db, filters, user, params)
    where_sql = f"{where_sql} AND normalized_patient_encounter_id IS NOT NULL"

    grouped = f"""
        SELECT
            normalized_patient_encounter_id,
            MAX(patient_encounter_uuid) AS patient_encounter_uuid,
            MAX(encounter_name) AS encounter_name,
            MAX(patient_identifier) AS patient_identifier,
            MAX(project_title) AS project_title,
            MAX(normalized_capture_date) AS normalized_capture_date,
            MAX(inference_created_at) AS latest_inference_at,
            COUNT(DISTINCT image_uuid) FILTER (WHERE image_source <> 'encounter' AND image_uuid IS NOT NULL) AS image_count,
            COUNT(DISTINCT inference_run_key) AS run_count,
            COUNT(DISTINCT inference_run_key) FILTER (WHERE inference_status = 'failed') AS failed_count,
            COUNT(*) FILTER (WHERE result_type = 'positive') AS positive_count,
            COUNT(*) FILTER (WHERE result_type = 'negative') AS negative_count,
            COUNT(*) FILTER (WHERE result_type = 'inconclusive') AS inconclusive_count,
            CASE
                WHEN COUNT(*) FILTER (WHERE result_type = 'positive') > 0 THEN 'positive'
                WHEN COUNT(*) FILTER (WHERE result_type = 'inconclusive') > 0 THEN 'inconclusive'
                WHEN COUNT(*) FILTER (WHERE inference_status <> 'success') > 0 THEN 'inconclusive'
                WHEN COUNT(*) FILTER (WHERE result_type = 'negative') = COUNT(*) THEN 'negative'
                ELSE 'inconclusive'
            END AS encounter_result_type,
            JSONB_AGG(
                JSONB_BUILD_OBJECT(
                    'image_uuid', image_uuid,
                    'inference_run_id', inference_run_id,
                    'inference_kind', inference_kind,
                    'image_filename', image_filename,
                    'disease_name', disease_name,
                    'model', ai_model_name || ' ' || ai_model_version,
                    'status', inference_status,
                    'result_type', result_type,
                    'ai_grade_name', ai_grade_name,
                    'ai_probability', ai_probability,
                    'inference_created_at', inference_created_at,
                    'error_code', error_code,
                    'error_message', error_message
                )
                ORDER BY inference_created_at DESC, inference_run_id DESC, disease_name, image_uuid
            ) FILTER (WHERE image_uuid IS NOT NULL) AS image_results
        FROM {STATS_SOURCE}
        WHERE {where_sql}
        GROUP BY normalized_patient_encounter_id
    """
    total_sql = f"SELECT COUNT(*) FROM ({grouped}) encounter_rows"
    total = db.execute(_statement(total_sql, params), params).scalar_one()
    sql = f"""
        SELECT *
        FROM ({grouped}) encounter_rows
        ORDER BY latest_inference_at DESC, normalized_patient_encounter_id DESC
        LIMIT :limit OFFSET :offset
    """
    rows = [dict(row) for row in db.execute(_statement(sql, params), params).mappings().all()]
    return {"rows": rows, "pagination": _pagination(int(total), clean_page, clean_page_size)}


def retry_failed_inference_run(
    db: Session,
    user: Any,
    *,
    inference_run_id: int,
    remote_addr: str | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"inference_run_id": inference_run_id}
    where_sql = " AND ".join(
        [
            "inference_run_id = :inference_run_id",
            "is_latest_for_task_model IS TRUE",
            "inference_status = 'failed'",
            "inference_kind = 'glaucoma_task'",
            *_scope_clause(db, user, retry=True),
        ]
    )
    sql = f"""
        SELECT
            task_id,
            project_id,
            lab_unit_id,
            image_filename,
            image_uuid,
            error_code
        FROM {STATS_SOURCE}
        WHERE {where_sql}
        LIMIT 1
    """
    row = db.execute(_statement(sql, params), params).mappings().first()
    if row is None:
        raise ValueError("No retryable failed inference run was found.")

    task_id = int(row["task_id"])
    job_token = db_create_job(
        [f"task:{task_id}"],
        [],
        uploader_user_id=user.id,
        uploader_username=getattr(user, "username", None),
        uploader_ip=remote_addr,
        lab_unit_id=row["lab_unit_id"],
        project_id=row["project_id"],
        upload_type="wai_api_statistics_retry",
        upload_kind="remote_inference",
    )
    enqueue_task(
        "celery_tasks.tasks.wadhwani_tasks.run_wadhwani_glaucoma_batch_task",
        job_token,
        [task_id],
        user_id=user.id,
    )
    return {
        "job_token": job_token,
        "queued_task_id": task_id,
        "image_uuid": row["image_uuid"],
        "image_filename": row["image_filename"],
        "previous_error_code": row["error_code"],
    }
