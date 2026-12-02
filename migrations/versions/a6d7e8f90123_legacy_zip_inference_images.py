"""Link encounter AI image results to legacy ZIP files.

Revision ID: a6d7e8f90123
Revises: f9a2b3c4d5e6
"""
from alembic import op
import sqlalchemy as sa

revision = "a6d7e8f90123"
down_revision = "f9a2b3c4d5e6"
branch_labels = None
depends_on = None
TABLE = "encounter_ai_image_results"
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
            COALESCE(image.project_id, encounter.project_id) AS project_id,
            project.title AS project_title,
            COALESCE(encounter.lab_unit_id, grading_task.lab_unit_id) AS lab_unit_id,
            COALESCE(image.hospital_id, lab_unit.hospital_id) AS hospital_id,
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
            'encounter_set_image'::text AS image_source,
            image.uuid AS image_uuid,
            COALESCE(image.edited_filename, image.original_filename) AS image_filename,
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
        JOIN encounter_set_images AS image ON image.id = image_result.encounter_set_image_id
        JOIN encounter_ai_output_targets AS target
          ON target.ai_model_id = run.ai_model_id AND target.active = true
        JOIN diseases AS disease ON disease.id = target.disease_id
        LEFT JOIN encounter_ai_target_results AS target_result
          ON target_result.image_result_id = image_result.id
         AND target_result.output_target_id = target.id
        LEFT JOIN grades AS grade ON grade.id = target_result.grade_id
        LEFT JOIN grading_tasks AS grading_task ON grading_task.id = grade.task_id
        LEFT JOIN lab_units AS lab_unit ON lab_unit.id = encounter.lab_unit_id
        LEFT JOIN projects AS project ON project.id = COALESCE(image.project_id, encounter.project_id)
        """
VIEW_SQL = """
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


def upgrade():
    bind = op.get_bind()
    columns = {c['name']: c for c in sa.inspect(bind).get_columns(TABLE)}
    if 'encounter_file_id' not in columns:
        op.add_column(TABLE, sa.Column('encounter_file_id', sa.Integer(), nullable=True))
    if not columns['encounter_set_image_id']['nullable']:
        op.alter_column(TABLE, 'encounter_set_image_id', existing_type=sa.Integer(), nullable=True)
    inspector = sa.inspect(bind)
    if not any('encounter_file_id' in fk['constrained_columns'] for fk in inspector.get_foreign_keys(TABLE)):
        op.create_foreign_key('fk_encounter_ai_image_file', TABLE, 'encounter_files', ['encounter_file_id'], ['id'], ondelete='RESTRICT')
    if 'ix_encounter_ai_image_results_encounter_file_id' not in {i['name'] for i in inspector.get_indexes(TABLE)}:
        op.create_index('ix_encounter_ai_image_results_encounter_file_id', TABLE, ['encounter_file_id'])
    if 'uq_encounter_ai_image_result_file' not in {c['name'] for c in inspector.get_unique_constraints(TABLE)}:
        op.create_unique_constraint('uq_encounter_ai_image_result_file', TABLE, ['run_id', 'encounter_file_id'])
    if 'ck_encounter_ai_image_one_source' not in {c['name'] for c in inspector.get_check_constraints(TABLE)}:
        op.create_check_constraint('ck_encounter_ai_image_one_source', TABLE, '(encounter_set_image_id IS NOT NULL) <> (encounter_file_id IS NOT NULL)')

    if sa.inspect(bind).has_table("wai_api_statistics_rows_v"):
        op.execute(VIEW_SQL)


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {c['name'] for c in inspector.get_columns(TABLE)}
    if 'encounter_file_id' not in columns:
        return
    if bind.execute(sa.text('SELECT EXISTS (SELECT 1 FROM encounter_ai_image_results WHERE encounter_file_id IS NOT NULL)')).scalar():
        raise RuntimeError('Cannot downgrade while legacy ZIP inference results exist; preserve/export them before reverting.')
    if inspector.has_table("wai_api_statistics_rows_v"):
        op.execute(OLD_VIEW_SQL)
    if 'ck_encounter_ai_image_one_source' in {c['name'] for c in inspector.get_check_constraints(TABLE)}:
        op.drop_constraint('ck_encounter_ai_image_one_source', TABLE, type_='check')
    if 'uq_encounter_ai_image_result_file' in {c['name'] for c in inspector.get_unique_constraints(TABLE)}:
        op.drop_constraint('uq_encounter_ai_image_result_file', TABLE, type_='unique')
    for fk in inspector.get_foreign_keys(TABLE):
        if 'encounter_file_id' in fk['constrained_columns']:
            op.drop_constraint(fk['name'], TABLE, type_='foreignkey')
    if 'ix_encounter_ai_image_results_encounter_file_id' in {i['name'] for i in inspector.get_indexes(TABLE)}:
        op.drop_index('ix_encounter_ai_image_results_encounter_file_id', table_name=TABLE)
    op.drop_column(TABLE, 'encounter_file_id')
    op.alter_column(TABLE, 'encounter_set_image_id', existing_type=sa.Integer(), nullable=False)
