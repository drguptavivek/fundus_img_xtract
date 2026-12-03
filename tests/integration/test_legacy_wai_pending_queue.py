"""Pending queue filters, verification-only editing and request defaults."""
from uuid import uuid4

import pytest
from sqlalchemy import select

from models import (DiabeticRetinopathyReport, GlaucomaReport, EncounterFile, GradingTask,
    DirectImageUpload, Grade, DiseaseGrading, Project, PatientEncounters, ZipFile)
from remote_inference import dr_dme_service
from remote_inference.legacy_zip import service
from remote_inference.legacy_zip.direct_candidates import list_pending
from remote_inference.models import EncounterAIInferenceRun
from tests.integration.test_legacy_zip_wai import legacy  # noqa: F401
from tests.unit.remote_inference.test_dr_dme_persistence import Client


@pytest.mark.parametrize('kind', ['dr', 'glaucoma', 'both', 'none'])
def test_report_status_filters_do_not_enforce_workflow(legacy, kind):
    if kind in ('dr', 'both'):
        legacy.db.add(DiabeticRetinopathyReport(patient_encounter_id=legacy.encounter.id, result='No DR'))
    if kind in ('glaucoma', 'both'):
        legacy.db.add(GlaucomaReport(patient_encounter_id=legacy.encounter.id, result='No glaucoma'))
    legacy.db.flush()
    for option in ('dr', 'glaucoma', 'both', 'none'):
        page = service.list_candidates(legacy.user.id, service.Filters(report_status=option, status='outstanding'))
        assert page.total == (1 if kind == option else 0)
    page = service.list_candidates(legacy.user.id, service.Filters(status='outstanding',
        dr_report='present' if kind in ('dr', 'both') else 'absent',
        glaucoma_report='present' if kind in ('glaucoma', 'both') else 'absent'))
    assert page.total == 1


def test_outstanding_filters_both_workflows_on_server(legacy):
    legacy.db.add(EncounterAIInferenceRun(patient_encounter_id=legacy.encounter.id,
        ai_model_id=legacy.dr.ai_model_id, request_id=legacy.encounter.uuid, source='manual', status='success'))
    legacy.db.flush()
    assert service.list_candidates(legacy.user.id, service.Filters(status='outstanding')).total == 0
    assert service.list_candidates(legacy.user.id, service.Filters(workflow='both', status='outstanding')).total == 1
    page = service.list_candidates(legacy.user.id, service.Filters(workflow='both', status='outstanding', wai_dr='present', wai_glaucoma='absent'))
    assert page.total == 1 and page.rows[0].has_wai_dr_result and not page.rows[0].has_wai_glaucoma_result
    assert service.list_candidates(legacy.user.id, service.Filters(workflow='both', status='outstanding', wai_dr='absent')).total == 0


@pytest.mark.parametrize('metadata,present', [(None, False), ({}, False), ({'patient_age_yrs': None}, False),
    ({'patient_age_yrs': ''}, False), ({'patient_age_yrs': 0}, True), ({'patient_age_yrs': 74}, True),
    ({'patient_age_yrs': '74'}, True), ({'patient': {'age': 65}}, True)])
def test_stored_age_filter_does_not_count_request_fallback(legacy, metadata, present):
    legacy.encounter.metadata_json = metadata; legacy.db.flush()
    for value in ('present', 'missing'):
        page = service.list_candidates(legacy.user.id, service.Filters(status='outstanding', age_status=value))
        assert page.total == int((value == 'present') == present)


@pytest.mark.parametrize('args', [{'age_status': 'invalid'}, {'dr_report': 'invalid'}, {'wai_glaucoma': 'invalid'}])
def test_presence_filters_reject_invalid_values(args):
    with pytest.raises(service.LegacyError):
        service.Filters.parse(args)


def test_both_eyes_filter_requires_at_least_one_of_each_and_keeps_whole_encounter(legacy):
    filters = service.Filters.parse({'status': 'outstanding', 'laterality': 'both_eyes'})
    assert service.list_candidates(legacy.user.id, filters).total == 0
    second = EncounterFile(patient_encounter_id=legacy.encounter.id, filename=uuid4().hex+'.jpg',
        file_type='image', eye_side='OD')
    legacy.db.add(second); legacy.db.flush()
    assert service.list_candidates(legacy.user.id, filters).total == 0
    second.eye_side = ' OS '
    legacy.db.add(EncounterFile(patient_encounter_id=legacy.encounter.id, filename=uuid4().hex+'.jpg',
        file_type='image', eye_side='cannot_tell'))
    legacy.db.flush(); legacy.db.expire(legacy.encounter, ['encounter_files'])
    page = service.list_candidates(legacy.user.id, filters)
    assert page.total == 1 and page.rows[0].image_count == 3
    assert page.rows[0].eyes == {'right': 1, 'left': 1}


def test_zip_page_can_select_more_than25_up_to100(legacy):
    for index in range(25):
        archive = ZipFile(zip_filename=uuid4().hex+'.zip', md5_hash=uuid4().hex,
            upload_date=legacy.encounter.zip_file.upload_date)
        legacy.db.add(archive); legacy.db.flush()
        legacy.db.add(PatientEncounters(name='Batch test', patient_id=f'BATCH-{index}',
            capture_date='2025-04-01', capture_date_dt=legacy.encounter.capture_date_dt,
            zip_file_id=archive.id, is_set_based=False, lab_unit_id=legacy.encounter.lab_unit_id,
            encounter_verified_status='verified'))
    legacy.db.flush()
    page = service.list_candidates(legacy.user.id, service.Filters())
    assert page.page_size == 100 and len(page.rows) == 26


def test_queue_includes_unverified_and_deep_links_first_missing_eye(legacy, auth_client_factory):
    legacy.encounter.encounter_verified_status = None
    legacy.image.eye_side = 'cannot_tell'
    client = auth_client_factory(legacy.user)
    payload = client.get('/api/remote-inference/legacy-zips/candidates?status=outstanding&laterality=ambiguous').json
    row = payload['rows'][0]
    assert row['ambiguous_image_count'] == 1 and row['patient_id'] == 'OLD-001'
    assert f'image_id={legacy.image.id}' in row['review_url']
    assert not row['workflows']['dr_dme']['eligible']
    assert client.get(row['review_url']).status_code == 200
    page = client.get('/uploads/legacy-zips/wadhwani_inference')
    assert page.status_code == 200 and b'data-metadata-url' not in page.data
    assert b'Remidio DR report' in page.data
    assert b'id="legacy-reports"' not in page.data and b'id="legacy-disease"' not in page.data
    assert b'-pending-v4' in page.data
    assert b'id="legacy-missing-eyes"' not in page.data
    assert b'<option value="both">Either DR/DME or glaucoma</option>' in page.data


def test_disease_filter_uses_existing_image_assignment_not_wai_created_tasks(legacy, core_test_data):
    disease = core_test_data['glaucoma']
    task = GradingTask(encounter_file_id=legacy.image.id, disease_id=disease.id,
        lab_unit_id=legacy.encounter.lab_unit_id, task_source='legacy_wai_manual', grading_target_level='image')
    legacy.db.add(task); legacy.db.flush()
    filters = service.Filters(status='outstanding', disease_id=disease.id)
    assert service.list_candidates(legacy.user.id, filters).total == 0
    task.task_source = 'upload'
    legacy.db.flush()
    page = service.list_candidates(legacy.user.id, filters)
    assert page.total == 1 and page.rows[0].image_diseases == (disease.name,)


def test_missing_demographics_default_only_in_request_and_record_assumption(legacy):
    legacy.encounter.metadata_json = {'unrelated': 'preserved'}
    class Capture(Client):
        def submit(self, **kwargs):
            assert kwargs['patient']['age'] == 120
            assert 'sex' not in kwargs['patient']
            return super().submit(**kwargs)
    result = dr_dme_service.run_encounter_inference(encounter_id=legacy.encounter.id,
        requested_by_user_id=legacy.user.id, source='manual', client=Capture())
    assert result.status == 'success'
    run = legacy.db.get(EncounterAIInferenceRun, result.run_id)
    assert run.request_manifest_json['demographic_assumptions']['age']['value'] == 120
    assert legacy.encounter.metadata_json == {'unrelated': 'preserved'}
    assert service.list_candidates(legacy.user.id, service.Filters()).rows[0].age is None


def test_patient_edit_api_moved_to_verification_and_scoped(legacy, auth_client_factory, monkeypatch):
    client = auth_client_factory(legacy.user)
    old = f'/api/remote-inference/legacy-zips/encounters/{legacy.encounter.id}/patient-metadata'
    assert client.patch(old, json={'age': 61, 'sex': 'male'}).status_code == 410
    new = f'/api/verification/legacy-zips/encounters/{legacy.encounter.id}/patient-metadata'
    assert client.post(new, json={'age': 61, 'sex': 'male'}).status_code == 200
    assert legacy.encounter.metadata_json['patient_age_yrs'] == 61
    assert client.post(new, json={'age': 121, 'sex': 'male'}).status_code == 400
    import re
    monkeypatch.setitem(client.application.config, 'WTF_CSRF_ENABLED', True)
    assert client.post(new, json={'age': 60, 'sex': 'female'}).status_code == 400
    page = client.get(f'/verify_remedio/edit/{legacy.encounter.id}')
    token = re.search(rb'<meta name="csrf-token" content="([^"]+)"', page.data).group(1).decode()
    response = client.post(new, data={'age': '60', 'sex': 'female', 'csrf_token': token}, headers={'Referer': page.request.url})
    assert response.status_code == 303, response.get_data(as_text=True)


def test_direct_pending_list_excludes_completed_and_project_uploads(legacy, core_test_data, auth_client_factory):
    disease = core_test_data['glaucoma']
    upload = DirectImageUpload(uuid=str(uuid4()), filename='direct.jpg', folder_rel='files/direct', file_hash=uuid4().hex,
        uploader_id=legacy.user.id, hospital_id=legacy.image.hospital_id, lab_unit_id=legacy.encounter.lab_unit_id,
        disease_id=disease.id, camera_id=core_test_data['camera'].id, area_id=core_test_data['area'].id)
    legacy.db.add(upload); legacy.db.flush()
    assert list_pending(legacy.user.id, service.Filters())['total'] == 1
    assert list_pending(legacy.user.id, service.Filters(report_status='dr'))['total'] == 0
    project = Project(title='Pending queue other project', code=uuid4().hex[:10], active=True)
    legacy.db.add(project); legacy.db.flush()
    upload.project_id = project.id; legacy.db.flush()
    assert list_pending(legacy.user.id, service.Filters())['total'] == 0
    upload.project_id = None; legacy.db.flush()
    task = GradingTask(direct_image_upload_id=upload.id, disease_id=disease.id,
        lab_unit_id=upload.lab_unit_id, grading_target_level='image')
    legacy.db.add(task); legacy.db.flush()
    model = service.integrations(legacy.db)['glaucoma']
    grade = legacy.db.scalar(select(DiseaseGrading).where(DiseaseGrading.disease_id == disease.id))
    legacy.db.add(Grade(task_id=task.id, grader_user_id=legacy.user.id, role_slot='ai',
        ai_model_id=model.ai_model_id, disease_grading_id=grade.id)); legacy.db.flush()
    assert list_pending(legacy.user.id, service.Filters())['total'] == 0
    client = auth_client_factory(legacy.user)
    assert client.get('/api/remote-inference/legacy-zips/direct-candidates').status_code == 200
