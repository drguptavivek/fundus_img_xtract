"""Scoped manual jobs for existing verified ZIP encounters; never an ingestion hook."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import json
import logging
from uuid import uuid4

from sqlalchemy import select, func
from sqlalchemy.orm import selectinload, aliased

from auth.utils import utcnow
from db_transaction_manager import transaction_scope
from models import AIInferenceRun, AIModelIntegration, EncounterFile, Grade, GradingTask, Job, JobItem, LabUnit, PatientEncounters, User
from remote_inference.models import EncounterAIInferenceRun, EncounterAIImageResult, EncounterAITargetResult
from utils.celery_helpers import enqueue_task
from utils.error_sanitization import sanitize_exception_message
from utils.log_sanitize import sanitize_log_value
from verify_remedio.access import classical_verification_rows
from .images import select_images

JOB_TYPE = "legacy_zip_wai_manual"
WORKFLOWS = frozenset({"dr_dme", "glaucoma"})
MAX_ENCOUNTERS = 100
logger = logging.getLogger("wai")


class LegacyError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Filters:
    start: date | None = None
    end: date | None = None
    lab_id: int | None = None
    page: int = 1
    workflow: str = "dr_dme"
    status: str = "all"
    laterality: str = "all"
    report_status: str = "all"
    disease_id: int | None = None
    age_status: str = 'all'
    dr_report: str = 'all'
    glaucoma_report: str = 'all'
    wai_dr: str = 'all'
    wai_glaucoma: str = 'all'

    @classmethod
    def parse(cls, args):
        try:
            start = date.fromisoformat(args['start']) if args.get('start') else None
            end = date.fromisoformat(args['end']) if args.get('end') else None
            lab = int(args['lab_id']) if args.get('lab_id') else None
            page = int(args.get('page', 1))
            if page < 1 or (lab is not None and lab < 1) or (start and end and start > end):
                raise ValueError()
            workflow = args.get('workflow', 'dr_dme')
            status = args.get('status', 'all')
            laterality = args.get('laterality', 'all')
            report_status = args.get('report_status', 'all')
            disease_id = int(args['disease_id']) if args.get('disease_id') else None
            age_status = args.get('age_status', 'all')
            if age_status not in ('all', 'present', 'missing'):
                raise ValueError()
            presence = tuple(args.get(key, 'all') for key in ('dr_report', 'glaucoma_report', 'wai_dr', 'wai_glaucoma'))
            if any(value not in ('all', 'present', 'absent') for value in presence):
                raise ValueError()
            if report_status not in ('all', 'dr', 'glaucoma', 'both', 'none') or (disease_id is not None and disease_id < 1):
                raise ValueError()
            if workflow not in (*WORKFLOWS, 'both') or status not in ('all', 'pending', 'failed', 'success', 'outstanding') or laterality not in ('all', 'ambiguous', 'both_eyes'):
                raise ValueError()
            return cls(start, end, lab, page, workflow, status, laterality, report_status, disease_id, age_status, *presence)
        except (ValueError, TypeError):
            raise LegacyError('Invalid capture-date range, lab or page.') from None


@dataclass(frozen=True)
class ManualSelection:
    encounter_ids: tuple[int, ...]
    workflows: tuple[str, ...]

    @classmethod
    def parse(cls, payload):
        if not isinstance(payload, dict) or set(payload) != {'encounter_ids', 'workflows'}:
            raise LegacyError('Provide encounter_ids and workflows only.')
        ids, workflows = payload['encounter_ids'], payload['workflows']
        if not isinstance(ids, list) or not ids or len(ids) > MAX_ENCOUNTERS or any(type(i) is not int or i < 1 for i in ids) or len(set(ids)) != len(ids):
            raise LegacyError('Select 1–100 distinct encounter IDs.')
        if not isinstance(workflows, list) or not workflows or any(not isinstance(w, str) or w not in WORKFLOWS for w in workflows) or len(set(workflows)) != len(workflows):
            raise LegacyError('Choose dr_dme, glaucoma, or both.')
        return cls(tuple(ids), tuple(workflows))


@dataclass(frozen=True)
class PatientMetadata:
    age: int
    sex: str

    @classmethod
    def parse(cls, payload):
        if not isinstance(payload, dict) or set(payload) != {'age', 'sex'}:
            raise LegacyError('Provide age and sex only.')
        age, sex = payload['age'], payload['sex']
        if isinstance(age, bool) or not isinstance(age, int) or not 0 <= age <= 120 or sex not in ('male', 'female', 'other'):
            raise LegacyError('Age must be an integer 0–120; sex must be male, female or other.')
        return cls(age, sex)


@dataclass(frozen=True)
class Candidate:
    id: int
    uuid: str
    capture_date: str | None
    lab: str
    image_count: int
    eyes: dict
    age: int | None
    sex: str | None
    workflows: dict
    ambiguous_image_count: int = 0
    has_dr_report: bool = False
    has_glaucoma_report: bool = False
    image_diseases: tuple[str, ...] = ()
    patient_id: str | None = None
    review_image_id: int | None = None
    has_wai_dr_result: bool = False
    has_wai_glaucoma_result: bool = False
    excluded_image_count: int = 0


@dataclass(frozen=True)
class CandidatePage:
    rows: tuple[Candidate, ...]
    page: int
    total: int
    page_size: int = MAX_ENCOUNTERS
    labs: tuple[dict, ...] = ()
    diseases: tuple[dict, ...] = ()

    def to_dict(self):
        return asdict(self)


def actor(db, user_id):
    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise LegacyError('Active account required.', 403)
    return user


def scoped(db, user):
    return classical_verification_rows(db, db.query(PatientEncounters), user).filter(
        PatientEncounters.zip_file_id.is_not(None), PatientEncounters.is_set_based.is_(False)
    )


def load_encounters(db, user_id, encounter_ids):
    user = actor(db, user_id)
    encounters = scoped(db, user).options(
        selectinload(PatientEncounters.encounter_files).selectinload(EncounterFile.s3_config),
        selectinload(PatientEncounters.zip_file), selectinload(PatientEncounters.lab_unit),
    ).filter(PatientEncounters.id.in_(encounter_ids)).all()
    result = {e.id: e for e in encounters}
    if set(result) != set(encounter_ids):
        raise LegacyError('ZIP encounter not found or outside your scope.', 404)
    return result


def load_encounter(db, user_id, encounter_id):
    return load_encounters(db, user_id, [encounter_id])[encounter_id]


def integrations(db):
    from remote_inference.dr_dme_service import PROVIDER
    from utils.wadhwani_glaucoma_selector import get_linked_wadhwani_integration
    dr = db.execute(select(AIModelIntegration).where(AIModelIntegration.provider == PROVIDER, AIModelIntegration.is_enabled.is_(True))).scalar_one_or_none()
    from remote_inference.dr_dme_service import _validate_output_mappings, EncounterInferenceError
    dr_issues = []
    if dr:
        try:
            _validate_output_mappings(db, dr.ai_model_id)
        except EncounterInferenceError as exc:
            dr_issues.append(str(exc))
    else:
        dr_issues.append('DR/DME integration is not enabled.')
    glaucoma = get_linked_wadhwani_integration(db)
    return {'dr_dme': dr, 'glaucoma': glaucoma, 'dr_issues': dr_issues}


def readiness(encounter, models, db):
    from remote_inference.dr_dme_service import evaluate_encounter
    images, issues = select_images(encounter)
    dr = evaluate_encounter(encounter, require_verified=True)
    dr_issues = list(dr.issues)
    gl_issues = list(issues)
    dr_issues.extend(models['dr_issues'])
    if not models['glaucoma']:
        gl_issues.append('Glaucoma integration is not enabled.')
    return images, dr, {'dr_dme': dr_issues, 'glaucoma': gl_issues}


def _labelled_eye_clause(eye=None):
    normalized = func.lower(func.replace(func.trim(func.coalesce(EncounterFile.eye_side, '')), '_', ' '))
    right, left = ('od', 'r', 'right', 'right eye'), ('os', 'l', 'left', 'left eye')
    return normalized.in_(right if eye == 'right' else left if eye == 'left' else right + left)


def _image_disease_query():
    # Historical ZIPs have no image disease column. Use their existing task
    # assignments, excluding tasks introduced by these WAI inference workflows.
    return select(GradingTask.disease_id).join(EncounterFile, EncounterFile.id == GradingTask.encounter_file_id).where(
        func.coalesce(GradingTask.task_source, '').notin_(('legacy_wai_manual', 'madhunetra_dr_dme')))


def status_clause(models, workflow, status):
    from sqlalchemy import true, false, or_
    if workflow == 'both':
        if status != 'outstanding':
            raise LegacyError('Both workflows require outstanding status.')
        return or_(*(status_clause(models, w, status) for w in WORKFLOWS))
    if status == 'outstanding':
        return ~status_clause(models, workflow, 'success') if models[workflow] else true()
    if status == 'all':
        return true()
    model = models[workflow]
    if model is None:
        return true() if status == 'pending' else false()
    if workflow == 'dr_dme':
        runs = select(EncounterAIInferenceRun.id).where(EncounterAIInferenceRun.patient_encounter_id == PatientEncounters.id, EncounterAIInferenceRun.ai_model_id == model.ai_model_id).correlate(PatientEncounters)
        if status == 'success':
            return runs.where(EncounterAIInferenceRun.status.in_(['success', 'partial'])).exists()
        if status == 'failed':
            return runs.where(EncounterAIInferenceRun.status == 'failed').exists()
        return ~runs.exists()
    graded = select(Grade.id).join(GradingTask, GradingTask.id == Grade.task_id).where(GradingTask.encounter_file_id == EncounterFile.id, Grade.ai_model_id == model.ai_model_id, Grade.role_slot == 'ai').correlate(EncounterFile).exists()
    files = select(EncounterFile.id).where(
        EncounterFile.patient_encounter_id == PatientEncounters.id,
        EncounterFile.is_not_gradable.is_(False), _labelled_eye_clause(),
    ).correlate(PatientEncounters)
    missing = files.where(~graded).exists()
    failures = select(AIInferenceRun.id).join(GradingTask, GradingTask.id == AIInferenceRun.task_id).where(GradingTask.encounter_file_id == EncounterFile.id, AIInferenceRun.ai_model_id == model.ai_model_id, AIInferenceRun.status == 'failed').correlate(EncounterFile).exists()
    failed = files.where(~graded, failures).exists()
    if status == 'success':
        return files.exists() & ~missing
    return failed if status == 'failed' else files.exists() & missing & ~failed


def list_candidates(user_id, filters):
    from remote_inference.dr_dme_service import normalize_eye
    with transaction_scope() as db:
        user = actor(db, user_id)
        models = integrations(db)
        lab_option = aliased(LabUnit)
        labs = tuple({'id': lid, 'name': name} for lid, name in scoped(db, user).join(lab_option, lab_option.id == PatientEncounters.lab_unit_id).with_entities(lab_option.id, lab_option.name).distinct().order_by(lab_option.name).all())
        from models import Disease
        disease_rows = _image_disease_query().where(EncounterFile.patient_encounter_id.in_(scoped(db, user).with_entities(PatientEncounters.id)))
        diseases = tuple({'id': d.id, 'name': d.name} for d in db.scalars(select(Disease).where(Disease.id.in_(disease_rows)).order_by(Disease.name)))
        query = scoped(db, user).filter(status_clause(models, filters.workflow, filters.status))
        if filters.status != 'outstanding':
            query = query.filter(PatientEncounters.encounter_verified_status == 'verified')
        if filters.start:
            query = query.filter(PatientEncounters.capture_date_dt >= filters.start)
        if filters.end:
            query = query.filter(PatientEncounters.capture_date_dt <= filters.end)
        if filters.lab_id:
            query = query.filter(PatientEncounters.lab_unit_id == filters.lab_id)
        if filters.report_status != 'all':
            has_dr, has_gl = PatientEncounters.dr_reports.any(), PatientEncounters.glaucoma_reports.any()
            query = query.filter(has_dr if filters.report_status in ('dr', 'both') else ~has_dr,
                                 has_gl if filters.report_status in ('glaucoma', 'both') else ~has_gl)
        for value, predicate in (
            (filters.dr_report, PatientEncounters.dr_reports.any()),
            (filters.glaucoma_report, PatientEncounters.glaucoma_reports.any()),
            (filters.wai_dr, status_clause(models, 'dr_dme', 'success')),
            (filters.wai_glaucoma, status_clause(models, 'glaucoma', 'success')),
        ):
            if value != 'all':
                query = query.filter(predicate if value == 'present' else ~predicate)
        if filters.disease_id:
            query = query.filter(_image_disease_query().where(
                EncounterFile.patient_encounter_id == PatientEncounters.id,
                GradingTask.disease_id == filters.disease_id,
            ).correlate(PatientEncounters).exists())
        if filters.age_status != 'all':
            from sqlalchemy import or_
            has_age = or_(*(func.coalesce(func.jsonb_path_exists(
                PatientEncounters.metadata_json,
                f'$.**."{key}" ? (@.type() == "number" || (@.type() == "string" && @ != ""))',
            ), False) for key in ('patient_age_yrs', 'age', 'patient_age', 'age_yrs')))
            query = query.filter(has_age if filters.age_status == 'present' else ~has_age)
        if filters.laterality == 'ambiguous':
            query = query.filter(select(EncounterFile.id).where(
                EncounterFile.patient_encounter_id == PatientEncounters.id,
                EncounterFile.is_not_gradable.is_(False),
                ~_labelled_eye_clause(),
            ).correlate(PatientEncounters).exists())
        elif filters.laterality == 'both_eyes':
            for eye in ('right', 'left'):
                query = query.filter(select(EncounterFile.id).where(
                    EncounterFile.patient_encounter_id == PatientEncounters.id,
                    EncounterFile.is_not_gradable.is_(False),
                    _labelled_eye_clause(eye),
                ).correlate(PatientEncounters).exists())
        total = query.count()
        encounters = query.options(selectinload(PatientEncounters.encounter_files), selectinload(PatientEncounters.lab_unit), selectinload(PatientEncounters.dr_reports), selectinload(PatientEncounters.glaucoma_reports)).order_by(PatientEncounters.capture_date_dt, PatientEncounters.id).offset((filters.page-1)*MAX_ENCOUNTERS).limit(MAX_ENCOUNTERS).all()
        ids = [e.id for e in encounters]
        disease_names = {}
        for eid, name in db.execute(_image_disease_query().with_only_columns(EncounterFile.patient_encounter_id, Disease.name).join(Disease, Disease.id == GradingTask.disease_id).where(EncounterFile.patient_encounter_id.in_(ids)).distinct()):
            disease_names.setdefault(eid, []).append(name)
        dr_runs = {r.patient_encounter_id: r for r in db.execute(select(EncounterAIInferenceRun).options(selectinload(EncounterAIInferenceRun.image_results).selectinload(EncounterAIImageResult.target_results).selectinload(EncounterAITargetResult.output_target)).where(EncounterAIInferenceRun.patient_encounter_id.in_(ids), EncounterAIInferenceRun.ai_model_id == models['dr_dme'].ai_model_id)).scalars()} if models['dr_dme'] else {}
        image_ids = [i.id for e in encounters for i in e.encounter_files]
        graded = set()
        failed = set()
        if models['glaucoma'] and image_ids:
            model_id = models['glaucoma'].ai_model_id
            graded = set(db.execute(select(GradingTask.encounter_file_id).join(Grade, Grade.task_id == GradingTask.id).where(GradingTask.encounter_file_id.in_(image_ids), Grade.ai_model_id == model_id, Grade.role_slot == 'ai')).scalars())
            failed = set(db.execute(select(GradingTask.encounter_file_id).join(AIInferenceRun, AIInferenceRun.task_id == GradingTask.id).where(GradingTask.encounter_file_id.in_(image_ids), AIInferenceRun.ai_model_id == model_id, AIInferenceRun.status == 'failed')).scalars()) - graded
        rows = []
        for e in encounters:
            images, dr, blockers = readiness(e, models, db)
            run = dr_runs.get(e.id)
            dr_status = run.status if run else 'pending'
            complete = sum(i.image_id in graded for i in images)
            gl_status = 'success' if images and complete == len(images) else ('partial' if complete else ('failed' if any(i.image_id in failed for i in images) else 'pending'))
            unlabelled = [image for image in e.encounter_files if not image.is_not_gradable and normalize_eye(image.eye_side) is None]
            rows.append(Candidate(e.id, e.uuid, e.capture_date_dt.isoformat() if e.capture_date_dt else None, e.lab_unit.name, len(e.encounter_files), {eye: sum(i.eye == eye for i in images) for eye in ('right','left')}, dr.age, dr.sex, {
                'dr_dme': {'eligible': not blockers['dr_dme'], 'issues': blockers['dr_dme'], 'status': dr_status, 'error': run.error_message if run else None, 'report_id': run.report_id if run else None, 'results': [{'image_id': image.encounter_file_id, 'eye': image.submitted_eye, 'quality': image.quality_state, 'grades': {target.output_target.target_key: target.mapped_grade for target in image.target_results}} for image in run.image_results] if run else []},
                'glaucoma': {'eligible': not blockers['glaucoma'], 'issues': blockers['glaucoma'], 'status': gl_status, 'graded_images': complete},
            }, ambiguous_image_count=len(unlabelled), has_dr_report=bool(e.dr_reports), has_glaucoma_report=bool(e.glaucoma_reports), image_diseases=tuple(sorted(disease_names.get(e.id, []))), patient_id=e.patient_id, review_image_id=unlabelled[0].id if unlabelled else None, has_wai_dr_result=dr_status in ('success', 'partial'), has_wai_glaucoma_result=gl_status == 'success', excluded_image_count=sum(bool(image.is_not_gradable) for image in e.encounter_files)))
        return CandidatePage(tuple(rows), filters.page, total, labs=labs, diseases=diseases)


def active_workflows(db, encounter_id: int) -> dict[str, str]:
    rows = db.execute(select(JobItem.filename, JobItem.state).join(Job).where(
        Job.upload_type == JOB_TYPE,
        Job.status.in_(("queued", "processing")),
        JobItem.state.in_(("queued", "processing")),
        JobItem.filename.in_([f"{workflow}:{encounter_id}" for workflow in WORKFLOWS]),
    )).all()
    return {filename.split(":", 1)[0]: state for filename, state in rows}


def save_patient_metadata(user_id: int, encounter_id: int, metadata_input: PatientMetadata):
    age, sex = metadata_input.age, metadata_input.sex
    with transaction_scope() as db:
        encounter = load_encounter(db, user_id, encounter_id)
        db.query(PatientEncounters).filter_by(id=encounter_id).with_for_update().one()
        if active_workflows(db, encounter_id):
            raise LegacyError('Wait for the active inference job before editing patient metadata.', 409)
        metadata = dict(encounter.metadata_json or {})
        metadata.update(patient_age_yrs=age, sex=sex)
        metadata['legacy_wai_patient_updated_by'] = user_id
        metadata['legacy_wai_patient_updated_at'] = utcnow().isoformat()
        encounter.metadata_json = metadata


def create_job(user_id: int, selection: ManualSelection, remote_ip: str | None = None):
    ids, workflows = selection.encounter_ids, selection.workflows
    with transaction_scope() as db:
        user = actor(db, user_id)
        models = integrations(db)
        # Serialize against image verification before reading the selected images.
        db.query(User).filter_by(id=user_id).with_for_update().one()
        scoped(db, user).filter(PatientEncounters.id.in_(ids)).order_by(PatientEncounters.id).with_for_update(of=PatientEncounters).all()
        encounters = load_encounters(db, user_id, ids)
        for eid in ids:
            e = encounters[eid]
            _, _, blockers = readiness(e, models, db)
            for workflow in workflows:
                if blockers[workflow]:
                    raise LegacyError(f'{e.uuid}: ' + '; '.join(blockers[workflow]), 409)
        active = db.query(Job).filter(Job.upload_type == JOB_TYPE, Job.uploader_user_id == user_id, Job.status.in_(['queued','processing'])).first()
        if active:
            return active.token
        item_keys = [f'{w}:{eid}' for eid in ids for w in workflows]
        conflict = db.query(JobItem.id).join(Job).filter(Job.upload_type == JOB_TYPE, Job.status.in_(['queued', 'processing']), JobItem.filename.in_(item_keys)).first()
        if conflict:
            raise LegacyError('One of these encounters already has an active inference job.', 409)
        job = Job(token=uuid4().hex, status='queued', upload_type=JOB_TYPE, upload_kind='zip', uploader_user_id=user_id, uploader_username=user.username, uploader_ip=remote_ip)
        db.add(job); db.flush()
        db.add_all(JobItem(job_id=job.id, filename=f'{workflow}:{eid}', state='queued', uploader_user_id=user_id) for eid in ids for workflow in workflows)
        token = job.token
    try:
        enqueue_task('celery_tasks.tasks.wadhwani_tasks.run_legacy_zip_wai_task', token, user_id=user_id)
    except Exception:
        from job_store import db_set_job_status, db_set_item_state
        for eid in ids:
            for w in workflows:
                db_set_item_state(token, f'{w}:{eid}', 'error', json.dumps({'message': 'Could not queue inference; retry this selection.'}))
        db_set_job_status(token, 'error', error='Could not queue inference.')
        raise LegacyError('Could not queue inference; retry this selection.', 503) from None
    return token


def get_job(user_id, token):
    with transaction_scope() as db:
        user = actor(db, user_id)
        job = db.query(Job).options(selectinload(Job.items)).filter_by(token=token, upload_type=JOB_TYPE).first()
        if not job or (job.uploader_user_id != user_id and not user.has_role('admin')):
            raise LegacyError('Job not found.', 404)
        encounters=load_encounters(db, user_id, [int(i.filename.split(':')[1]) for i in job.items])
        rows=[]
        for item in job.items:
            workflow, raw_id = item.filename.split(':')
            encounter = encounters[int(raw_id)]
            rows.append({'workflow':workflow, 'encounter_id':encounter.id, 'uuid':encounter.uuid, 'state':item.state, 'detail':json.loads(item.detail or '{}')})
        return {'token':token, 'status':job.status, 'error':job.error, 'items':rows}


def execute_encounter(user_id, encounter_id, workflow):
    from remote_inference.dr_dme_service import run_encounter_inference
    from services.wadhwani_glaucoma_inference import run_task_inference
    from utils.wadhwani_glaucoma_selector import get_glaucoma_disease
    with transaction_scope() as db:
        e = load_encounter(db, user_id, encounter_id)
        images, _, blockers = readiness(e, integrations(db), db)
        if blockers[workflow]:
            raise LegacyError('; '.join(blockers[workflow]), 409)
        if workflow == 'glaucoma':
            disease = get_glaucoma_disease(db)
            if disease is None:
                raise LegacyError('Glaucoma disease is not configured.', 409)
            db.query(PatientEncounters).filter_by(id=encounter_id).with_for_update().one()
            task_ids=[]
            for image in images:
                task=db.execute(select(GradingTask).where(GradingTask.encounter_file_id == image.image_id, GradingTask.disease_id == disease.id)).scalar_one_or_none()
                if task is None:
                    task=GradingTask(encounter_file_id=image.image_id, disease_id=disease.id, lab_unit_id=e.lab_unit_id, task_source='legacy_wai_manual', grading_target_level='image')
                    db.add(task); db.flush()
                if task.lab_unit_id != e.lab_unit_id:
                    raise LegacyError('Existing task has inconsistent lab lineage.', 409)
                task_ids.append((image.image_id, task.id))
    if workflow == 'dr_dme':
        result=run_encounter_inference(encounter_id=encounter_id, requested_by_user_id=user_id, source='manual')
        return {'status':result.status, 'run_id':result.run_id, 'report_id':result.report_id, 'request_id':result.request_id, 'reused':result.reused}
    results=[]
    for image_id, tid in task_ids:
        with transaction_scope() as db:
            e=load_encounter(db,user_id,encounter_id)
            current, issues=select_images(e)
            if issues or {i.image_id for i in current} != {i for i,_ in task_ids}:
                raise LegacyError('Verification, images or labels changed during processing.',409)
        result=run_task_inference(task_id=tid, requested_by_user_id=user_id, force=False)
        results.append({'image_id':image_id,'task_id':tid,'status':result.status,'message':result.message,'error_code':result.error_code,'grade':getattr(result, 'grade_impression', None)})
    return {'status':'success' if all(r['status'] in ('success', 'skipped') for r in results) else 'failed','images':results}


def process_job(token, user_id):
    from job_store import db_set_job_status, db_set_item_state
    from utils.materialized_view_scheduler import refresh_ai_inference_runs_materialized_view
    with transaction_scope() as db:
        job=db.query(Job).options(selectinload(Job.items)).filter_by(token=token,upload_type=JOB_TYPE,uploader_user_id=user_id).first()
        if not job or job.status in ('done','error','partial'):
            return
        keys=[i.filename for i in job.items if i.state not in ('ok','error')]
    db_set_job_status(token,'processing')
    for key in keys:
        workflow,eid=key.split(':')
        db_set_item_state(token,key,'processing',json.dumps({'message':'Submitting verified ZIP images.'}))
        try:
            detail=execute_encounter(user_id,int(eid),workflow)
            state='ok' if detail['status'] in ('success','partial') else 'error'
        except Exception as exc:
            logger.error('legacy_wai_failure job=%s encounter_id=%s workflow=%s stage=%s http_status=%s error_code=%s', sanitize_log_value(token), sanitize_log_value(eid), sanitize_log_value(workflow), sanitize_log_value(getattr(exc, 'step', 'processing')), sanitize_log_value(getattr(exc, 'status_code', None)), sanitize_log_value(getattr(exc, 'code', 'inference_failed')))
            detail={'message':sanitize_log_value(sanitize_exception_message(str(exc)),max_len=1000),'error_code':getattr(exc,'code','inference_failed'),'http_status':getattr(exc,'status_code',None)}
            state='error'
        db_set_item_state(token,key,state,json.dumps(detail))
    with transaction_scope() as db:
        items=db.query(JobItem).join(Job).filter(Job.token==token).all()
        errors=sum(i.state=='error' for i in items)
    db_set_job_status(token,'error' if errors==len(items) else ('partial' if errors else 'done'))
    refresh_ai_inference_runs_materialized_view()
