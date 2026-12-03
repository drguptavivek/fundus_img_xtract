"""Materialize the encounter DR/DME + legacy ZIP branch of the WAI statistics view.

The second branch of wai_api_statistics_rows_v was a live ~15-table join that
ran (twice, because of the scope sub-select) on every statistics request.
Move it into encounter_ai_inference_runs_mv, refreshed with
ai_inference_runs_mv after inference jobs and by the scheduler.

Revision ID: b7e8f9a01234
Revises: a6d7e8f90123
"""

import sqlalchemy as sa
from alembic import op

revision = "b7e8f9a01234"
down_revision = "a6d7e8f90123"
branch_labels = None
depends_on = None

MV = "encounter_ai_inference_runs_mv"
VIEW = "wai_api_statistics_rows_v"

BRANCH_SQL = """
        SELECT
            'encounter_dr_dme'::text AS inference_kind,
            'encounter_dr_dme:' || run.id::text AS inference_run_key,
            'encounter_dr_dme:' || run.id::text || ':' || image_result.id::text || ':' || target.id::text
                AS inference_row_key,
            run.id AS inference_run_id,
            grading_task.id AS task_id,
            grading_task.uuid AS task_uuid,
            target.disease_id,
            disease.name AS disease_name,
            COALESCE(image.project_id, legacy_image.project_id, encounter.project_id) AS project_id,
            project.title AS project_title,
            COALESCE(encounter.lab_unit_id, grading_task.lab_unit_id) AS lab_unit_id,
            COALESCE(image.hospital_id, legacy_image.hospital_id, lab_unit.hospital_id) AS hospital_id,
            run.ai_model_id,
            ai_model.name AS ai_model_name,
            ai_model.version AS ai_model_version,
            CASE
                WHEN run.status IN ('presigning', 'uploading', 'submitting') THEN 'running'
                ELSE run.status
            END AS inference_status,
            CASE
                WHEN run.status NOT IN ('success', 'partial') THEN NULL
                WHEN lower(COALESCE(target_result.mapped_grade, '')) IN (
                    'mild dr', 'moderate npdr', 'severe npdr', 'pdr',
                    'dme present', 'm1 referable diabetic maculopathy'
                ) THEN 'positive'
                WHEN lower(COALESCE(target_result.mapped_grade, '')) IN (
                    'no dr', 'no dme', 'm0 no dme'
                ) THEN 'negative'
                ELSE 'inconclusive'
            END AS result_type,
            true AS is_latest_for_task_model,
            CASE WHEN image_result.encounter_file_id IS NOT NULL THEN 'encounter_file'::text ELSE 'encounter_set_image'::text END AS image_source,
            COALESCE(image.uuid, legacy_image.uuid) AS image_uuid,
            COALESCE(image.edited_filename, image.original_filename, legacy_image.filename) AS image_filename,
            encounter.id AS normalized_patient_encounter_id,
            encounter.uuid AS patient_encounter_uuid,
            encounter.name AS encounter_name,
            encounter.patient_id AS patient_identifier,
            encounter.capture_date_dt AS normalized_capture_date,
            run.created_at AS inference_created_at,
            run.finished_at AS inference_finished_at,
            target_result.mapped_grade AS ai_grade_name,
            target_result.raw_score AS ai_probability,
            target_result.raw_label AS api_prediction,
            NULL::text AS api_predicted_class,
            target_result.raw_label AS api_predicted_class_name,
            run.http_status,
            run.error_code,
            run.error_message
        FROM encounter_ai_inference_runs AS run
        JOIN ai_models AS ai_model ON ai_model.id = run.ai_model_id
        JOIN patient_encounters AS encounter ON encounter.id = run.patient_encounter_id
        JOIN encounter_ai_image_results AS image_result ON image_result.run_id = run.id
        LEFT JOIN encounter_set_images AS image ON image.id = image_result.encounter_set_image_id
        LEFT JOIN encounter_files AS legacy_image ON legacy_image.id = image_result.encounter_file_id
        JOIN encounter_ai_output_targets AS target
          ON target.ai_model_id = run.ai_model_id AND target.active = true
        JOIN diseases AS disease ON disease.id = target.disease_id
        LEFT JOIN encounter_ai_target_results AS target_result
          ON target_result.image_result_id = image_result.id
         AND target_result.output_target_id = target.id
        LEFT JOIN grades AS grade ON grade.id = target_result.grade_id
        LEFT JOIN grading_tasks AS grading_task ON grading_task.id = grade.task_id
        LEFT JOIN lab_units AS lab_unit ON lab_unit.id = encounter.lab_unit_id
        LEFT JOIN projects AS project ON project.id = COALESCE(image.project_id, legacy_image.project_id, encounter.project_id)
"""

COLUMNS = """
            inference_kind,
            inference_run_key,
            inference_row_key,
            inference_run_id,
            task_id,
            task_uuid,
            disease_id,
            disease_name,
            project_id,
            project_title,
            lab_unit_id,
            hospital_id,
            ai_model_id,
            ai_model_name,
            ai_model_version,
            inference_status,
            result_type,
            is_latest_for_task_model,
            image_source,
            image_uuid,
            image_filename,
            normalized_patient_encounter_id,
            patient_encounter_uuid,
            encounter_name,
            patient_identifier,
            normalized_capture_date,
            inference_created_at,
            inference_finished_at,
            ai_grade_name,
            ai_probability,
            api_prediction,
            api_predicted_class,
            api_predicted_class_name,
            http_status,
            error_code,
            error_message
"""

MV1_COLUMNS = """
    mv.inference_run_id,
            mv.task_id,
            mv.task_uuid,
            mv.disease_id,
            mv.disease_name,
            mv.project_id,
            mv.project_title,
            mv.lab_unit_id,
            mv.hospital_id,
            mv.ai_model_id,
            mv.ai_model_name,
            mv.ai_model_version,
            mv.inference_status,
            mv.result_type,
            mv.is_latest_for_task_model,
            mv.image_source,
            mv.image_uuid,
            mv.image_filename,
            mv.normalized_patient_encounter_id,
            mv.patient_encounter_uuid,
            mv.encounter_name,
            mv.patient_identifier,
            mv.normalized_capture_date,
            mv.inference_created_at,
            mv.inference_finished_at,
            mv.ai_grade_name,
            mv.ai_probability,
            mv.api_prediction,
            mv.api_predicted_class,
            mv.api_predicted_class_name,
            mv.http_status,
            mv.error_code,
            mv.error_message
"""

INDEXES = (
    ("ix_encounter_ai_runs_mv_row_key", "inference_row_key", True),
    ("ix_encounter_ai_runs_mv_project", "project_id", False),
    ("ix_encounter_ai_runs_mv_lab_unit", "lab_unit_id", False),
    ("ix_encounter_ai_runs_mv_hospital", "hospital_id", False),
    ("ix_encounter_ai_runs_mv_encounter", "normalized_patient_encounter_id", False),
    ("ix_encounter_ai_runs_mv_created", "inference_created_at", False),
)

# Previous definition (live join), restored on downgrade.
OLD_VIEW_SQL = """
        CREATE OR REPLACE VIEW wai_api_statistics_rows_v AS
        SELECT
            'glaucoma_task'::text AS inference_kind,
            'glaucoma_task:' || mv.inference_run_id::text AS inference_run_key,
            'glaucoma_task:' || mv.inference_run_id::text AS inference_row_key,
            mv.inference_run_id,
            mv.task_id,
            mv.task_uuid,
            mv.disease_id,
            mv.disease_name,
            mv.project_id,
            mv.project_title,
            mv.lab_unit_id,
            mv.hospital_id,
            mv.ai_model_id,
            mv.ai_model_name,
            mv.ai_model_version,
            mv.inference_status,
            mv.result_type,
            mv.is_latest_for_task_model,
            mv.image_source,
            mv.image_uuid,
            mv.image_filename,
            mv.normalized_patient_encounter_id,
            mv.patient_encounter_uuid,
            mv.encounter_name,
            mv.patient_identifier,
            mv.normalized_capture_date,
            mv.inference_created_at,
            mv.inference_finished_at,
            mv.ai_grade_name,
            mv.ai_probability,
            mv.api_prediction,
            mv.api_predicted_class,
            mv.api_predicted_class_name,
            mv.http_status,
            mv.error_code,
            mv.error_message
        FROM ai_inference_runs_mv AS mv

        UNION ALL

        SELECT
            'encounter_dr_dme'::text AS inference_kind,
            'encounter_dr_dme:' || run.id::text AS inference_run_key,
            'encounter_dr_dme:' || run.id::text || ':' || image_result.id::text || ':' || target.id::text
                AS inference_row_key,
            run.id AS inference_run_id,
            grading_task.id AS task_id,
            grading_task.uuid AS task_uuid,
            target.disease_id,
            disease.name AS disease_name,
            COALESCE(image.project_id, legacy_image.project_id, encounter.project_id) AS project_id,
            project.title AS project_title,
            COALESCE(encounter.lab_unit_id, grading_task.lab_unit_id) AS lab_unit_id,
            COALESCE(image.hospital_id, legacy_image.hospital_id, lab_unit.hospital_id) AS hospital_id,
            run.ai_model_id,
            ai_model.name AS ai_model_name,
            ai_model.version AS ai_model_version,
            CASE
                WHEN run.status IN ('presigning', 'uploading', 'submitting') THEN 'running'
                ELSE run.status
            END AS inference_status,
            CASE
                WHEN run.status NOT IN ('success', 'partial') THEN NULL
                WHEN lower(COALESCE(target_result.mapped_grade, '')) IN (
                    'mild dr', 'moderate npdr', 'severe npdr', 'pdr',
                    'dme present', 'm1 referable diabetic maculopathy'
                ) THEN 'positive'
                WHEN lower(COALESCE(target_result.mapped_grade, '')) IN (
                    'no dr', 'no dme', 'm0 no dme'
                ) THEN 'negative'
                ELSE 'inconclusive'
            END AS result_type,
            true AS is_latest_for_task_model,
            CASE WHEN image_result.encounter_file_id IS NOT NULL THEN 'encounter_file'::text ELSE 'encounter_set_image'::text END AS image_source,
            COALESCE(image.uuid, legacy_image.uuid) AS image_uuid,
            COALESCE(image.edited_filename, image.original_filename, legacy_image.filename) AS image_filename,
            encounter.id AS normalized_patient_encounter_id,
            encounter.uuid AS patient_encounter_uuid,
            encounter.name AS encounter_name,
            encounter.patient_id AS patient_identifier,
            encounter.capture_date_dt AS normalized_capture_date,
            run.created_at AS inference_created_at,
            run.finished_at AS inference_finished_at,
            target_result.mapped_grade AS ai_grade_name,
            target_result.raw_score AS ai_probability,
            target_result.raw_label AS api_prediction,
            NULL::text AS api_predicted_class,
            target_result.raw_label AS api_predicted_class_name,
            run.http_status,
            run.error_code,
            run.error_message
        FROM encounter_ai_inference_runs AS run
        JOIN ai_models AS ai_model ON ai_model.id = run.ai_model_id
        JOIN patient_encounters AS encounter ON encounter.id = run.patient_encounter_id
        JOIN encounter_ai_image_results AS image_result ON image_result.run_id = run.id
        LEFT JOIN encounter_set_images AS image ON image.id = image_result.encounter_set_image_id
        LEFT JOIN encounter_files AS legacy_image ON legacy_image.id = image_result.encounter_file_id
        JOIN encounter_ai_output_targets AS target
          ON target.ai_model_id = run.ai_model_id AND target.active = true
        JOIN diseases AS disease ON disease.id = target.disease_id
        LEFT JOIN encounter_ai_target_results AS target_result
          ON target_result.image_result_id = image_result.id
         AND target_result.output_target_id = target.id
        LEFT JOIN grades AS grade ON grade.id = target_result.grade_id
        LEFT JOIN grading_tasks AS grading_task ON grading_task.id = grade.task_id
        LEFT JOIN lab_units AS lab_unit ON lab_unit.id = encounter.lab_unit_id
        LEFT JOIN projects AS project ON project.id = COALESCE(image.project_id, legacy_image.project_id, encounter.project_id)
        """


def _view_sql():
    return f"""
        CREATE OR REPLACE VIEW {VIEW} AS
        SELECT
            'glaucoma_task'::text AS inference_kind,
            'glaucoma_task:' || mv.inference_run_id::text AS inference_run_key,
            'glaucoma_task:' || mv.inference_run_id::text AS inference_row_key,
            {MV1_COLUMNS}
        FROM ai_inference_runs_mv AS mv
        UNION ALL
        SELECT {COLUMNS} FROM {MV}
    """


def _has_matview(bind, name):
    return bool(
        bind.execute(
            sa.text("SELECT 1 FROM pg_matviews WHERE matviewname = :n"), {"n": name}
        ).first()
    )


def _has_view(bind):
    return bool(
        bind.execute(sa.text("SELECT 1 FROM pg_views WHERE viewname = :n"), {"n": VIEW}).first()
    )


def upgrade():
    bind = op.get_bind()
    if not _has_view(bind):
        return
    if not _has_matview(bind, MV):
        op.execute(f"CREATE MATERIALIZED VIEW {MV} AS {BRANCH_SQL} WITH DATA")
    for name, column, unique in INDEXES:
        kind = "UNIQUE INDEX" if unique else "INDEX"
        op.execute(f"CREATE {kind} IF NOT EXISTS {name} ON {MV} ({column})")
    op.execute(_view_sql())
    op.execute(f"ANALYZE {MV}")


def downgrade():
    bind = op.get_bind()
    if _has_view(bind):
        op.execute(OLD_VIEW_SQL)
    op.execute(f"DROP MATERIALIZED VIEW IF EXISTS {MV}")
