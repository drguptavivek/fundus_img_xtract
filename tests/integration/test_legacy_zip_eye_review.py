"""Ambiguous-eye queue links to a scoped, functional legacy verification workflow."""
from contextlib import contextmanager

import pytest
from sqlalchemy import select

from models import LabUnit
from remote_inference.legacy_zip import service
from tests.integration.test_legacy_zip_wai import legacy  # noqa: F401
from verify_remedio.access import classical_verification_files


@pytest.mark.parametrize('label',['cannot_tell',None,'','OU'])
def test_ambiguous_filter_counts_images_and_links_to_verification(legacy,auth_client_factory,label):
    legacy.image.eye_side=label
    legacy.image.hospital_id=None
    legacy.db.flush()
    client=auth_client_factory(legacy.user)
    response=client.get('/api/remote-inference/legacy-zips/candidates?laterality=ambiguous')
    assert response.status_code==200
    assert response.json['total']==1
    row=response.json['rows'][0]
    assert row['id']==legacy.encounter.id and row['ambiguous_image_count']==1
    assert row['verify_url']==f'/verify_remedio/edit/{legacy.encounter.id}'
    assert not row['workflows']['dr_dme']['eligible']
    assert not row['workflows']['glaucoma']['eligible']


@pytest.mark.parametrize('label',['right','left','OD',' os ','RIGHT_EYE','left eye'])
def test_known_eye_aliases_are_not_in_ambiguous_queue(legacy,label):
    legacy.image.eye_side=label;legacy.db.flush()
    page=service.list_candidates(legacy.user.id,service.Filters(laterality='ambiguous'))
    assert page.total==0 and not page.rows


def test_review_null_hospital_image_set_os_and_leave_ambiguous_queue(legacy,auth_client_factory,monkeypatch):
    from utils import utilsImgServe
    legacy.image.eye_side='cannot_tell';legacy.image.hospital_id=None
    legacy.db.flush()
    @contextmanager
    def transaction():
        yield legacy.db
    monkeypatch.setattr(utilsImgServe,'transaction_scope',transaction)
    monkeypatch.setattr(utilsImgServe,'IMAGE_DIR',legacy.folder.parent)
    client=auth_client_factory(legacy.user)
    listing=client.get('/api/remote-inference/legacy-zips/candidates?laterality=ambiguous')
    url=listing.json['rows'][0]['verify_url']
    page=client.get(url)
    assert page.status_code==200
    assert b'OD / Right' in page.data and b'OS / Left' in page.data
    assert f'/api/verification/legacy-zips/encounters/{legacy.encounter.id}/images/{legacy.image.id}'.encode() in page.data
    partial=client.get(f'{url}/viewer/{legacy.image.id}')
    assert partial.status_code==200 and b'csrf_token' in partial.data
    media=client.get(f'/media/img/{legacy.image.uuid}')
    assert media.status_code==200 and media.content_type.startswith('image/')
    updated=client.post(f'{url}/mark_eye',data={'ef_id':legacy.image.id,'side':'left'},headers={'X-Requested-With':'XMLHttpRequest','Accept':'application/json'})
    assert updated.status_code==200 and updated.json['ok']
    legacy.db.refresh(legacy.image)
    assert legacy.image.eye_side=='left' and legacy.image.centering=='cannot_tell'
    assert legacy.image.hospital_id is None
    assert legacy.encounter.encounter_verified_status=='verified'
    after=client.get('/api/remote-inference/legacy-zips/candidates?laterality=ambiguous')
    assert after.json['total']==0
    assert not legacy.queued  # Correcting an eye never queues inference.


def test_review_does_not_admit_conflicting_image_hospital_or_other_project(legacy,auth_client_factory,core_test_data):
    other=legacy.db.merge(core_test_data['lab_b1'])
    legacy.image.hospital_id=other.hospital_id
    legacy.db.flush()
    client=auth_client_factory(legacy.user)
    visible=classical_verification_files(legacy.db,legacy.db.query(type(legacy.image)),legacy.user).filter_by(id=legacy.image.id).first()
    assert visible is None
    response=client.post(f'/verify_remedio/edit/{legacy.encounter.id}/mark_eye',data={'ef_id':legacy.image.id,'side':'left'},headers={'Accept':'application/json'})
    assert response.status_code==404
    assert legacy.image.eye_side=='right'


def test_non_zip_missing_hospital_is_not_admitted_by_legacy_fallback(legacy):
    legacy.encounter.zip_file_id=None
    legacy.image.hospital_id=None
    legacy.db.flush()
    assert classical_verification_files(legacy.db,legacy.db.query(type(legacy.image)),legacy.user).filter_by(id=legacy.image.id).first() is None


def test_laterality_filter_validation_and_page_control(legacy,auth_client_factory):
    client=auth_client_factory(legacy.user)
    assert client.get('/api/remote-inference/legacy-zips/candidates?laterality=invalid').status_code==400
    page=client.get('/uploads/legacy-zips/wadhwani_inference?laterality=ambiguous')
    assert page.status_code==200 and b'Ambiguous OD/OS only' in page.data
    assert b'Review ZIP OD/OS' in page.data
    assert b'/uploads/legacy-zips/wadhwani_inference?laterality=ambiguous' in page.data


def _review_payload(**updates):
    return {
        "side": "", "centering": "", "referral": "missing", "observation": "",
        "disposition": "excluded", "reason": "Non-fundus image", **updates,
    }


def _review_url(legacy, image_id):
    return f"/api/verification/legacy-zips/encounters/{legacy.encounter.id}/images/{image_id}"


def test_exclusion_removes_image_from_both_wai_workflows_and_missing_eye_counts(legacy, auth_client_factory, core_test_data):
    from grading.workbench.acquisition import acquire_task
    from grading.workbench.errors import NoEligibleWork
    from models import EncounterFile, GradingTask
    from remote_inference.legacy_zip.images import select_images

    db = legacy.db
    extra = EncounterFile(patient_encounter_id=legacy.encounter.id, filename="not_fundus.jpg", file_type="image")
    db.add(extra)
    db.flush()
    task = GradingTask(encounter_file_id=extra.id, disease_id=core_test_data["glaucoma"].id, lab_unit_id=legacy.encounter.lab_unit_id)
    db.add(task)
    db.flush()
    client = auth_client_factory(legacy.user)
    url = _review_url(legacy, extra.id)

    assert client.patch(url, json=_review_payload(reason="")).status_code == 400
    assert client.patch(url, json=_review_payload(observation="Field obscured")).status_code == 200
    db.refresh(extra)
    assert extra.is_not_gradable and extra.verifier_observation == "Field obscured"
    assert extra.not_gradable_reason == "Non-fundus image"
    images, issues = select_images(legacy.encounter)
    assert not issues and [image.image_id for image in images] == [legacy.image.id]
    assert not service.list_candidates(legacy.user.id, service.Filters(laterality="ambiguous")).rows
    row = service.list_candidates(legacy.user.id, service.Filters()).rows[0]
    assert row.excluded_image_count == 1 and row.image_count == 2 and row.ambiguous_image_count == 0
    assert all(workflow["eligible"] for workflow in row.workflows.values())
    assert not legacy.queued
    with pytest.raises(NoEligibleWork):
        acquire_task(db, user_id=legacy.user.id, task_uuid=task.uuid, role_slot="resident")

    restored = client.patch(url, json=_review_payload(side="left", centering="macula", referral="yes", disposition="included"))
    assert restored.status_code == 200
    db.refresh(extra)
    assert not extra.is_not_gradable and extra.not_gradable_reason is None and extra.eye_side == "left"
    assert db.get(GradingTask, task.id) is task
    assert client.get(url).json["review"]["referral"] == "yes"


def test_review_blocks_edits_during_queued_wai_and_enforces_image_scope(legacy, auth_client_factory, core_test_data):
    client = auth_client_factory(legacy.user)
    url = _review_url(legacy, legacy.image.id)
    service.create_job(legacy.user.id, service.ManualSelection((legacy.encounter.id,), ("glaucoma",)))
    assert client.patch(url, json=_review_payload()).status_code == 409
    assert not legacy.image.is_not_gradable
    other = legacy.db.merge(core_test_data["lab_b1"])
    legacy.image.hospital_id = other.hospital_id
    legacy.db.flush()
    assert client.get(url).status_code == 404
    assert client.patch(url, json=_review_payload()).status_code == 404


def test_verification_displays_persisted_wai_dr_dme_and_image_glaucoma(legacy, auth_client_factory, core_test_data):
    from models import AIModel, AIModelIntegration, DiseaseGrading, Grade, GradingTask
    from remote_inference import dr_dme_service
    from sqlalchemy import select
    from tests.unit.remote_inference.test_dr_dme_persistence import Client

    result = dr_dme_service.run_encounter_inference(
        encounter_id=legacy.encounter.id, requested_by_user_id=legacy.user.id, source="manual", client=Client(),
    )
    assert result.status == "success"
    db = legacy.db
    glaucoma = db.scalar(select(AIModelIntegration).where(AIModelIntegration.provider == "wadhwani_glaucoma"))
    if glaucoma is None:
        model = AIModel(name="Test legacy glaucoma verifier", version="1")
        db.add(model)
        db.flush()
        glaucoma = AIModelIntegration(
            ai_model_id=model.id, provider="wadhwani_glaucoma", is_enabled=False,
            client_id="test-client", bearer_token="fixture-only",
        )
        db.add(glaucoma)
        db.flush()
    task = GradingTask(
        encounter_file_id=legacy.image.id, disease_id=core_test_data["glaucoma"].id,
        lab_unit_id=legacy.encounter.lab_unit_id,
    )
    db.add(task)
    db.flush()
    label_id = db.scalar(select(DiseaseGrading.id).where(DiseaseGrading.disease_id == task.disease_id).limit(1))
    db.add(Grade(
        task_id=task.id, grader_user_id=legacy.user.id, role_slot="ai",
        ai_model_id=glaucoma.ai_model_id, disease_grading_id=label_id, grade_name="Glaucoma",
    ))
    db.flush()

    client = auth_client_factory(legacy.user)
    status = client.get(_review_url(legacy, legacy.image.id)).json["wai"]
    assert status["dr_dme_status"] == "success" and status["image_result"]["dr"]
    assert status["image_result"]["dme"]
    assert status["glaucoma_result"] == "Glaucoma" and status["glaucoma_grades"] == 1
    page = client.get(f"/verify_remedio/edit/{legacy.encounter.id}?image_id={legacy.image.id}")
    assert page.status_code == 200
    assert b"Encounter DR / DME" in page.data and b"Image glaucoma" in page.data
