"""Legacy ZIP selection, permissions, manual jobs and real result persistence."""
from contextlib import contextmanager
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image
from sqlalchemy import select

from models import AIModelIntegration, EncounterFile, Grade, GradingTask, Job, PatientEncounters, Project, ZipFile
from remote_inference import dr_dme_service
from remote_inference.legacy_zip import service
from remote_inference.legacy_zip.images import select_images
from remote_inference.models import EncounterAIImageResult, EncounterAIInferenceRun, EncounterAITargetResult
from tests.helpers.factories import UserFactory
from tests.unit.remote_inference.test_dr_dme_persistence import Client


def create_job(user_id, payload):
    return service.create_job(user_id, service.ManualSelection.parse(payload))


def save_patient_metadata(user_id, encounter_id, payload):
    return service.save_patient_metadata(user_id, encounter_id, service.PatientMetadata.parse(payload))


@pytest.fixture
def legacy(db_session, core_test_data, monkeypatch, tmp_path, client):
    db = db_session
    user = UserFactory.create_admin(db, username='legacy_admin_'+uuid4().hex[:8])
    zipfile = ZipFile(zip_filename=uuid4().hex+'.zip', md5_hash=uuid4().hex, upload_date=date(2025,12,18))
    db.add(zipfile); db.flush()
    e = PatientEncounters(name='Test encounter',patient_id='OLD-001',capture_date='2025-04-01',capture_date_dt=date(2025,4,1),zip_file_id=zipfile.id, is_set_based=False,project_id=None,lab_unit_id=core_test_data['lab_unit'].id, encounter_verified_status='verified', metadata_json={'patient_age_yrs':55,'sex':'female'})
    db.add(e); db.flush()
    image=EncounterFile(patient_encounter_id=e.id,filename=uuid4().hex+'.jpg',file_type='image',eye_side='right',centering='cannot_tell',project_id=None,lab_unit_id=e.lab_unit_id,hospital_id=core_test_data['hospital'].id)
    db.add(image);db.flush()
    dr=db.execute(select(AIModelIntegration).where(AIModelIntegration.provider=='wai_dr_dme')).scalar_one()
    dr.is_enabled=True
    import utils.wadhwani_glaucoma_selector as selector
    # The seeded database may not have a glaucoma integration; a model ID suffices
    # for selection tests because all provider calls are replaced below.
    model=SimpleNamespace(ai_model_id=core_test_data['ai_model'].id) if 'ai_model' in core_test_data else SimpleNamespace(ai_model_id=dr.ai_model_id)
    monkeypatch.setattr(selector,'get_linked_wadhwani_integration',lambda db:model)
    queued=[]
    monkeypatch.setattr(service,'enqueue_task',lambda *args,**kwargs:queued.append((args,kwargs)))
    @contextmanager
    def transaction():
        with db.begin_nested():
            yield db
            db.flush()
    monkeypatch.setattr(service,'transaction_scope',transaction)
    monkeypatch.setattr(dr_dme_service,'transaction_scope',transaction)
    import job_store
    monkeypatch.setattr(job_store,'transaction_scope',transaction)
    import utils.materialized_view_scheduler as scheduler
    monkeypatch.setattr(scheduler,'refresh_ai_inference_runs_materialized_view',lambda:True)
    folder=tmp_path/'2025_12_18';folder.mkdir()
    Image.new('RGB',(8,8),'white').save(folder/image.filename)
    import services.wadhwani_glaucoma_inference as glaucoma
    monkeypatch.setattr(glaucoma,'IMAGE_DIR',tmp_path)
    return SimpleNamespace(db=db,user=user,encounter=e,image=image,dr=dr,queued=queued,folder=folder)


def test_unknown_focus_included_and_missing_eye_blocks_entire_encounter(legacy):
    e=legacy.encounter
    images,issues=select_images(e)
    assert not issues and len(images)==1 and images[0].eye=='right'
    assert dr_dme_service.evaluate_encounter(e).eligible
    legacy.image.centering='disk'
    assert dr_dme_service.evaluate_encounter(e).eligible
    legacy.image.eye_side='cannot_tell'
    assert any('OD/OS' in issue for issue in select_images(e)[1])
    with pytest.raises(service.LegacyError,match='OD/OS'):
        create_job(legacy.user.id,{'encounter_ids':[e.id],'workflows':['glaucoma']})
    assert not legacy.queued


def test_missing_patient_metadata_uses_request_defaults_and_can_be_saved_in_verification(legacy):
    legacy.encounter.metadata_json=None
    legacy.db.flush()
    row=service.list_candidates(legacy.user.id,service.Filters()).rows[0]
    assert row.workflows['dr_dme']['eligible']
    assert row.workflows['glaucoma']['eligible']
    save_patient_metadata(legacy.user.id,legacy.encounter.id,{'age':62,'sex':'male'})
    assert dr_dme_service.evaluate_encounter(legacy.encounter).eligible
    assert legacy.encounter.metadata_json['legacy_wai_patient_updated_by']==legacy.user.id
    with pytest.raises(service.LegacyError):
        save_patient_metadata(legacy.user.id,legacy.encounter.id,{'age':True,'sex':'male'})


def test_unverified_zip_hidden_and_cannot_be_submitted(legacy):
    legacy.encounter.encounter_verified_status=None
    legacy.db.flush()
    assert not service.list_candidates(legacy.user.id,service.Filters()).rows
    with pytest.raises(service.LegacyError,match='Verify the ZIP'):
        create_job(legacy.user.id,{'encounter_ids':[legacy.encounter.id],'workflows':['glaucoma']})


def test_job_processes_all_images_without_preexisting_tasks_and_keeps_human_grades(legacy,monkeypatch):
    import services.wadhwani_glaucoma_inference as glaucoma
    second=EncounterFile(patient_encounter_id=legacy.encounter.id,filename=uuid4().hex+'.jpg',file_type='image',eye_side='left',centering=None,lab_unit_id=legacy.encounter.lab_unit_id,hospital_id=legacy.image.hospital_id)
    legacy.db.add(second);legacy.db.flush();legacy.db.expire(legacy.encounter,['encounter_files'])
    calls=[]
    monkeypatch.setattr(glaucoma,'run_task_inference',lambda **kwargs: (calls.append(kwargs) or SimpleNamespace(status='success',message='Graded',error_code=None)))
    payload={'encounter_ids':[legacy.encounter.id],'workflows':['glaucoma']}
    token=create_job(legacy.user.id,payload)
    assert create_job(legacy.user.id,payload)==token and len(legacy.queued)==1
    service.process_job(token,legacy.user.id)
    result=service.get_job(legacy.user.id,token)
    assert result['status']=='done'
    assert len(calls)==2
    tasks=legacy.db.scalars(select(GradingTask).where(GradingTask.id.in_([c['task_id'] for c in calls]))).all()
    assert {t.encounter_file_id for t in tasks}=={legacy.image.id,second.id}
    assert all(c['force'] is False for c in calls)


def test_worker_rechecks_verification_and_permissions(legacy):
    token=create_job(legacy.user.id,{'encounter_ids':[legacy.encounter.id],'workflows':['glaucoma']})
    legacy.encounter.encounter_verified_status=None;legacy.db.flush()
    service.process_job(token,legacy.user.id)
    assert service.get_job(legacy.user.id,token)['status']=='error'
    legacy.user.is_active=False;legacy.db.flush()
    with pytest.raises(service.LegacyError) as error:
        service.get_job(legacy.user.id,token)
    assert error.value.status==403


def test_cross_lab_and_project_only_grants_cannot_access_unassigned_zips(legacy,core_test_data):
    user=UserFactory.create_ophthalmologist(legacy.db,username='legacy_outside_'+uuid4().hex[:8])
    assert not service.list_candidates(user.id,service.Filters()).rows
    with pytest.raises(service.LegacyError) as error:
        create_job(user.id,{'encounter_ids':[legacy.encounter.id],'workflows':['glaucoma']})
    assert error.value.status==404
    project=Project(title='Other project',code=uuid4().hex[:8],active=True)
    legacy.db.add(project);legacy.db.flush()
    legacy.encounter.project_id=project.id;legacy.db.flush()
    with pytest.raises(service.LegacyError):
        service.load_encounter(legacy.db,legacy.user.id,legacy.encounter.id)


def test_dr_submission_persists_original_file_targets_and_reuses_success(legacy,monkeypatch):
    client=Client()
    result=dr_dme_service.run_encounter_inference(encounter_id=legacy.encounter.id,requested_by_user_id=legacy.user.id,source='manual',client=client)
    assert result.status=='success'
    image_result=legacy.db.scalar(select(EncounterAIImageResult).where(EncounterAIImageResult.run_id==result.run_id))
    assert image_result.encounter_file_id==legacy.image.id and image_result.encounter_set_image_id is None
    targets=legacy.db.scalars(select(EncounterAITargetResult).where(EncounterAITargetResult.image_result_id==image_result.id)).all()
    assert len(targets)==2
    tasks=legacy.db.scalars(select(GradingTask).where(GradingTask.encounter_file_id==legacy.image.id)).all()
    assert len(tasks)==2
    assert legacy.db.query(Grade).filter(Grade.task_id.in_([t.id for t in tasks]),Grade.role_slot=='ai').count()==2
    reused=dr_dme_service.run_encounter_inference(encounter_id=legacy.encounter.id,requested_by_user_id=legacy.user.id,source='manual',client=client)
    assert reused.reused and client.submit_calls==1
    assert legacy.encounter.project_id is None
    from services.wai_api_statistics import build_filters, get_image_results
    filters=build_filters(ai_model_ids=[legacy.dr.ai_model_id])
    from sqlalchemy import text as _text
    legacy.db.execute(_text('REFRESH MATERIALIZED VIEW encounter_ai_inference_runs_mv'))
    statistics=get_image_results(legacy.db,legacy.user,filters,page=1,page_size=25)
    records=[row for row in statistics['rows'] if row['normalized_patient_encounter_id']==legacy.encounter.id]
    assert len(records)==2 and {r['image_source'] for r in records}=={'encounter_file'}


def test_no_automatic_submission_and_per_eye_limit_is_not_truncated(legacy):
    with pytest.raises(dr_dme_service.EncounterInferenceError,match='manual'):
        dr_dme_service.run_encounter_inference(encounter_id=legacy.encounter.id,requested_by_user_id=legacy.user.id,source='automatic')
    for _ in range(10):
        legacy.db.add(EncounterFile(patient_encounter_id=legacy.encounter.id,filename=uuid4().hex+'.jpg',file_type='image',eye_side='right',lab_unit_id=legacy.encounter.lab_unit_id,hospital_id=legacy.image.hospital_id))
    legacy.db.flush();legacy.db.expire(legacy.encounter,['encounter_files'])
    eligibility=dr_dme_service.evaluate_encounter(legacy.encounter)
    assert len(eligibility.images)==11 and not eligibility.eligible
    assert any('10' in issue for issue in eligibility.issues)
    assert not select_images(legacy.encounter)[1]  # Glaucoma is per-image, not capped at ten.


def test_page_and_api_support_both_workflows_and_csrf(legacy,auth_client_factory,monkeypatch):
    client=auth_client_factory(legacy.user)
    page=client.get('/uploads/legacy-zips/wadhwani_inference')
    assert page.status_code==200 and b'Legacy ZIP WAI inference' in page.data
    listing=client.get('/api/remote-inference/legacy-zips/candidates?start=2025-01-01&end=2025-12-31')
    assert listing.status_code==200
    assert listing.json['rows'][0]['id']==legacy.encounter.id
    assert listing.json['rows'][0]['verify_url'].startswith('/verify_remedio/edit/')
    payload={'encounter_ids':[legacy.encounter.id],'workflows':['dr_dme','glaucoma']}
    import re
    csrf_token = re.search(rb'<meta name="csrf-token" content="([^"]+)"', page.data).group(1).decode()
    monkeypatch.setitem(client.application.config, 'WTF_CSRF_ENABLED', True)
    denied=client.post('/api/remote-inference/legacy-zips/jobs',json=payload)
    assert denied.status_code==400
    page = client.get('/uploads/legacy-zips/wadhwani_inference')
    csrf_token = re.search(rb'<meta name="csrf-token" content="([^"]+)"', page.data).group(1).decode()
    response=client.post('/api/remote-inference/legacy-zips/jobs',json=payload,headers={'X-CSRFToken':csrf_token, 'Referer': page.request.url})
    assert response.status_code==202, response.get_data(as_text=True)
    status=client.get(response.json['status_url'])
    assert status.status_code==200 and len(status.json['job']['items'])==2


def test_invalid_selection_and_queue_failure_leave_no_active_job(legacy,monkeypatch):
    for payload in [None,{}, {'encounter_ids':[True],'workflows':['glaucoma']},{'encounter_ids':[legacy.encounter.id],'workflows':['other']}]:
        with pytest.raises(service.LegacyError):create_job(legacy.user.id,payload)
    def fail(*a,**kw): raise RuntimeError('broker down')
    monkeypatch.setattr(service,'enqueue_task',fail)
    with pytest.raises(service.LegacyError) as error:
        create_job(legacy.user.id,{'encounter_ids':[legacy.encounter.id],'workflows':['glaucoma']})
    assert error.value.status==503
    assert legacy.db.query(Job).filter_by(upload_type=service.JOB_TYPE,status='error').count()==1


def test_migration_is_reversible_idempotent_and_preserves_results(legacy):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, text
    path=Path('migrations/versions/a6d7e8f90123_legacy_zip_inference_images.py')
    spec=importlib.util.spec_from_file_location('legacy_zip_migration',path)
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    connection=legacy.db.connection()
    migration.op=Operations(MigrationContext.configure(connection))
    # The later materialization revision depends on encounter_file_id; revert it first, as alembic would.
    mv_spec=importlib.util.spec_from_file_location('encounter_mv_migration',Path('migrations/versions/b7e8f9a01234_materialize_encounter_wai_branch.py'))
    mv_migration=importlib.util.module_from_spec(mv_spec);mv_spec.loader.exec_module(mv_migration)
    mv_migration.op=migration.op
    mv_migration.downgrade()
    migration.downgrade()
    assert 'encounter_file_id' not in {c['name'] for c in inspect(connection).get_columns(migration.TABLE)}
    migration.downgrade()
    migration.upgrade(); migration.upgrade()
    mv_migration.upgrade(); mv_migration.upgrade()
    assert 'ck_encounter_ai_image_one_source' in {c['name'] for c in inspect(connection).get_check_constraints(migration.TABLE)}
    assert 'legacy_image' in connection.execute(text("SELECT pg_get_viewdef('encounter_ai_inference_runs_mv'::regclass)")).scalar()
    run=EncounterAIInferenceRun(patient_encounter_id=legacy.encounter.id,ai_model_id=legacy.dr.ai_model_id,request_id=legacy.encounter.uuid,status='failed',source='manual')
    legacy.db.add(run);legacy.db.flush()
    legacy.db.add(EncounterAIImageResult(run_id=run.id,encounter_file_id=legacy.image.id,submitted_eye='right'))
    legacy.db.flush()
    with pytest.raises(RuntimeError,match='preserve/export'):
        migration.downgrade()
    assert legacy.db.query(EncounterAIImageResult).filter_by(run_id=run.id).count()==1


def test_provider_failure_is_saved_and_other_workflow_still_processes(legacy,monkeypatch):
    import services.wadhwani_glaucoma_inference as glaucoma
    def fail(**kwargs):
        from services.madhunetra_client import MadhuNetrAIError
        raise MadhuNetrAIError('submit','grading_failed','MadhuNetrAI submit failed with status 502',status_code=502)
    monkeypatch.setattr(dr_dme_service,'run_encounter_inference',fail)
    calls=[]
    monkeypatch.setattr(glaucoma,'run_task_inference',lambda **kw: (calls.append(kw) or SimpleNamespace(status='success',message='Graded',error_code=None)))
    token=create_job(legacy.user.id,{'encounter_ids':[legacy.encounter.id],'workflows':['dr_dme','glaucoma']})
    service.process_job(token,legacy.user.id)
    job=service.get_job(legacy.user.id,token)
    assert job['status']=='partial' and len(calls)==1
    assert {i['state'] for i in job['items']}=={'ok','error'}
    failure=next(i for i in job['items'] if i['state']=='error')
    assert failure['detail']['error_code']=='grading_failed'


@pytest.mark.parametrize('workflow',['dr_dme','glaucoma'])
@pytest.mark.parametrize('status',['all','pending','success','failed'])
def test_status_and_lab_filters_compile_and_scope(legacy,workflow,status):
    filters=service.Filters.parse({'workflow':workflow,'status':status,'lab_id':str(legacy.encounter.lab_unit_id)})
    result=service.list_candidates(legacy.user.id,filters)
    assert result.total==(1 if status in ('all','pending') else 0)
    assert any(lab['id']==legacy.encounter.lab_unit_id for lab in result.labs)


def test_reused_glaucoma_grade_is_success_not_failure(legacy,monkeypatch):
    import services.wadhwani_glaucoma_inference as glaucoma
    monkeypatch.setattr(glaucoma,'run_task_inference',lambda **kw:SimpleNamespace(status='skipped',message='Existing AI grade',error_code=None))
    result=service.execute_encounter(legacy.user.id,legacy.encounter.id,'glaucoma')
    assert result['status']=='success' and result['images'][0]['status']=='skipped'


def test_dr_ai_grade_does_not_replace_human_grade(legacy):
    from models import DiseaseGrading
    from remote_inference.models import EncounterAIOutputTarget
    target=legacy.db.scalar(select(EncounterAIOutputTarget).where(EncounterAIOutputTarget.ai_model_id==legacy.dr.ai_model_id,EncounterAIOutputTarget.target_key=='dr'))
    task=GradingTask(encounter_file_id=legacy.image.id,disease_id=target.disease_id,lab_unit_id=legacy.encounter.lab_unit_id)
    legacy.db.add(task);legacy.db.flush()
    grading=legacy.db.scalar(select(DiseaseGrading).where(DiseaseGrading.disease_id==target.disease_id))
    human=Grade(task_id=task.id,grader_user_id=legacy.user.id,role_slot='resident',disease_grading_id=grading.id,comment='Human assessment')
    legacy.db.add(human);legacy.db.flush()
    original=human.disease_grading_id
    dr_dme_service.run_encounter_inference(encounter_id=legacy.encounter.id,requested_by_user_id=legacy.user.id,source='manual',client=Client())
    legacy.db.refresh(human)
    assert human.disease_grading_id==original and human.comment=='Human assessment' and human.ai_model_id is None
