"""Only assessed eyes are submitted when a ZIP also contains unclear labels."""
from uuid import uuid4
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from models import DiseaseGrading, EncounterFile, Grade, GradingTask
from remote_inference import dr_dme_service
from remote_inference.legacy_zip import service
from remote_inference.models import EncounterAIImageResult
from tests.integration.test_legacy_zip_wai import legacy  # noqa: F401
from tests.unit.remote_inference.test_dr_dme_persistence import Client


@pytest.mark.parametrize('eye', [None, 'cannot_tell', 'OD/OS'])
def test_mixed_labels_submit_only_assessed_images_for_both_workflows(legacy, monkeypatch, eye):
    import services.wadhwani_glaucoma_inference as glaucoma

    unclear = EncounterFile(
        patient_encounter_id=legacy.encounter.id, filename=uuid4().hex+'.jpg',
        file_type='image', eye_side=eye, lab_unit_id=legacy.encounter.lab_unit_id,
        hospital_id=legacy.image.hospital_id,
    )
    legacy.db.add(unclear)
    legacy.db.flush()
    legacy.db.expire(legacy.encounter, ['encounter_files'])
    candidate = service.list_candidates(legacy.user.id, service.Filters()).rows[0]
    assert candidate.ambiguous_image_count == 1
    assert all(candidate.workflows[w]['eligible'] for w in ('dr_dme', 'glaucoma'))
    eligibility = dr_dme_service.evaluate_encounter(legacy.encounter)
    assert [image.image_id for image in eligibility.images] == [legacy.image.id]

    result = dr_dme_service.run_encounter_inference(
        encounter_id=legacy.encounter.id, requested_by_user_id=legacy.user.id,
        source='manual', client=Client(),
    )
    assert result.status == 'success'
    persisted = legacy.db.scalars(select(EncounterAIImageResult).where(
        EncounterAIImageResult.run_id == result.run_id)).all()
    assert {image.encounter_file_id for image in persisted} == {legacy.image.id}

    calls = []
    monkeypatch.setattr(glaucoma, 'run_task_inference', lambda **kwargs:
        calls.append(kwargs) or SimpleNamespace(status='success', message='Graded', error_code=None))
    token = service.create_job(legacy.user.id, service.ManualSelection.parse({
        'encounter_ids': [legacy.encounter.id], 'workflows': ['glaucoma'],
    }))
    service.process_job(token, legacy.user.id)
    assert service.get_job(legacy.user.id, token)['status'] == 'done'
    tasks = legacy.db.scalars(select(GradingTask).where(
        GradingTask.id.in_([call['task_id'] for call in calls]))).all()
    assert len(calls) == 1
    assert {task.encounter_file_id for task in tasks} == {legacy.image.id}
    model = service.integrations(legacy.db)['glaucoma']
    grading = legacy.db.scalar(select(DiseaseGrading).where(
        DiseaseGrading.disease_id == tasks[0].disease_id))
    legacy.db.add(Grade(task_id=tasks[0].id, grader_user_id=legacy.user.id, role_slot='ai',
        disease_grading_id=grading.id, ai_model_id=model.ai_model_id))
    legacy.db.flush()
    completed = service.list_candidates(legacy.user.id, service.Filters(
        workflow='glaucoma', status='success'))
    assert completed.total == 1
    assert completed.rows[0].workflows['glaucoma']['status'] == 'success'
    assert completed.rows[0].workflows['glaucoma']['graded_images'] == 1
    assert service.list_candidates(legacy.user.id, service.Filters(
        workflow='glaucoma', status='pending')).total == 0


def test_all_ambiguous_still_blocks_both_workflows(legacy):
    legacy.image.eye_side = 'cannot_tell'
    row = service.list_candidates(legacy.user.id, service.Filters()).rows[0]
    assert all(not row.workflows[w]['eligible'] for w in ('dr_dme', 'glaucoma'))
    assert any('OD/OS' in issue for issue in row.workflows['dr_dme']['issues'])


def test_mixed_labels_still_require_valid_patient_demographics(legacy):
    legacy.encounter.metadata_json = {'patient_age_yrs': 121, 'sex': 'invalid'}
    assert not dr_dme_service.evaluate_encounter(legacy.encounter).eligible
