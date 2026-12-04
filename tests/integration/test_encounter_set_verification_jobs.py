"""Background verification uses durable jobs and the same atomic domain rules."""
from contextlib import contextmanager
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import select

from models import EncounterSetImage, GradingTask, Job, JobItem, PatientEncounters, Role, User
from data_authorization.models import ProjectRoleGrant
from tests.helpers.factories import UserFactory
from tests.integration.test_verify_encounter_set_routes import encounter_set_data  # noqa: F401
from encounter_sets.verification import jobs
from encounter_sets.verification import service


@pytest.fixture
def job_runtime(client, db_session, monkeypatch):
    """Use savepoints to prove worker failures roll back each encounter separately."""
    @contextmanager
    def transaction():
        with db_session.begin_nested():
            yield db_session
            db_session.flush()
    monkeypatch.setattr(jobs, "transaction_scope", transaction)
    queued = []
    monkeypatch.setattr(jobs, "enqueue_task", lambda *args, **kwargs: queued.append((args, kwargs)))
    def no_inference(*args, **kwargs):
        raise AssertionError("Verification must not run WAI inference")
    monkeypatch.setattr(service, "create_wadhwani_task_ids_for_encounter", no_inference)
    return queued


def manager(db, data, username):
    user = UserFactory.create_admin(db, username=username)
    role = db.scalar(select(Role).where(Role.name == "data_manager"))
    db.add(ProjectRoleGrant(user_id=user.id, project_id=data["project"].id, role_id=role.id, scope_type="project", active=True))
    db.flush()
    return user


def privileged_actor(db, data, username, privilege):
    user = UserFactory.create_admin(db, username=username)
    if privilege == "project_pi":
        user.roles.clear()
        role = db.scalar(select(Role).where(Role.name == "project_pi"))
        if role is None:
            role = Role(name="project_pi")
            db.add(role)
            db.flush()
        db.add(ProjectRoleGrant(user_id=user.id, project_id=data["project"].id, role_id=role.id, scope_type="project", active=True))
    db.flush()
    return user


def selection(data):
    return jobs.VerificationRequest.parse(data["project"].id, {"date": "2023-10-27"})


@pytest.mark.parametrize("privilege", ["admin", "project_pi"])
def test_api_creates_durable_job_reuses_active_and_reports_completion(
    job_runtime, auth_client_factory, encounter_set_data, db_session, csrf_token, privilege
):
    user = privileged_actor(db_session, encounter_set_data, "verification_job_" + privilege, privilege)
    client = auth_client_factory(user)
    project_id = encounter_set_data["project"].id
    url = f"/api/projects/{project_id}/encounter-set-verification-jobs"
    response = client.post(url, json={"date": "2023-10-27"}, headers={"X-CSRFToken": csrf_token})
    assert response.status_code == 202
    payload = response.json["job"]
    assert payload["queued"] == 1
    assert not encounter_set_data["image"].is_reviewed
    repeated = client.post(url, json={"month": "2023-10"}, headers={"X-CSRFToken": csrf_token})
    assert repeated.json["job"]["token"] == payload["token"]
    assert len(job_runtime) == 1
    jobs.process_job(payload["token"])
    result = client.get(payload["status_url"])
    assert result.status_code == 200
    assert result.json["job"]["status"] == "done"
    assert result.json["job"]["verified"] == 1
    assert result.json["job"]["dates"][0]["date"] == "2023-10-27"
    assert encounter_set_data["image"].is_reviewed
    assert encounter_set_data["encounter"].encounter_verified_by == user.username
    assert encounter_set_data["encounter"].encounter_verified_at is not None
    assert db_session.query(GradingTask).filter_by(encounter_set_image_id=encounter_set_data["image"].id).count() > 0
    task_count = db_session.query(GradingTask).count()
    jobs.process_job(payload["token"])
    assert db_session.query(GradingTask).count() == task_count
    latest = client.get(url + "/latest")
    assert latest.json["job"]["token"] == payload["token"]


def test_worker_rolls_back_invalid_encounter_and_continues(
    job_runtime, encounter_set_data, db_session
):
    user = manager(db_session, encounter_set_data, "verification_job_rollback")
    bad = encounter_set_data["encounter"]
    bad.referral_suggestion = "yes"
    bad.referral_positive_diseases_json = ["not-a-project-disease"]
    good = PatientEncounters(uuid=str(uuid4()), name="Second", patient_id="JOB-GOOD", project_id=bad.project_id, lab_unit_id=bad.lab_unit_id, is_set_based=True, capture_date="2023-10-27", capture_date_dt=date(2023, 10, 27), referral_suggestion="no")
    db_session.add(good)
    db_session.flush()
    good_image = EncounterSetImage(uuid=str(uuid4()), patient_encounter_id=good.id, spatial_position=1, original_filename="good.jpg", folder_rel="test", hospital_id=encounter_set_data["image"].hospital_id, asset_kind="clinical_image", creates_task=True, visible_to_grader=True)
    db_session.add(good_image)
    db_session.flush()
    job = jobs.create_job(selection(encounter_set_data), user_id=user.id)
    jobs.process_job(job.token)
    result = jobs.get_job(job.token, user_id=user.id)
    assert result.status == "partial_error"
    assert result.failed == 1 and result.verified == 1
    assert "positive disease" in result.errors[0]["message"]
    db_session.refresh(encounter_set_data["image"])
    assert not encounter_set_data["image"].is_reviewed
    assert bad.encounter_verified_status != "verified"
    assert good.encounter_verified_status == "verified"


def test_worker_rechecks_permission_after_queueing(job_runtime, encounter_set_data, db_session):
    user = manager(db_session, encounter_set_data, "verification_job_revoked")
    job = jobs.create_job(selection(encounter_set_data), user_id=user.id)
    user.roles.clear()
    for grant in db_session.scalars(select(ProjectRoleGrant).where(ProjectRoleGrant.user_id == user.id)):
        grant.active = False
    db_session.flush()
    jobs.process_job(job.token)
    item = db_session.scalar(select(JobItem).join(Job).where(Job.token == job.token))
    assert item.state == "error"
    assert not encounter_set_data["image"].is_reviewed
    assert encounter_set_data["encounter"].encounter_verified_status != "verified"
    with pytest.raises(service.VerificationError) as error:
        jobs.get_job(job.token, user_id=user.id)
    assert error.value.status == 403


@pytest.mark.parametrize("status", ["verified", "excluded"])
def test_worker_skips_encounters_completed_after_queueing(job_runtime, encounter_set_data, db_session, status):
    user = manager(db_session, encounter_set_data, "verification_job_skip_" + status)
    job = jobs.create_job(selection(encounter_set_data), user_id=user.id)
    encounter_set_data["encounter"].encounter_verified_status = status
    db_session.flush()
    jobs.process_job(job.token)
    result = jobs.get_job(job.token, user_id=user.id)
    assert result.status == "done" and result.skipped == 1 and result.verified == 0
    assert not encounter_set_data["image"].is_reviewed


def test_job_creation_accepts_project_only_data_manager_and_hides_other_users_job(
    job_runtime, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    role = db_session.scalar(select(Role).where(Role.name == "data_manager"))
    user = UserFactory.create_ophthalmologist(db_session, username="verification_project_only")
    user.roles.clear()
    db_session.add(ProjectRoleGrant(user_id=user.id, project_id=encounter_set_data["project"].id, role_id=role.id, scope_type="project", active=True))
    db_session.flush()
    client = auth_client_factory(user)
    response = client.post(f'/api/projects/{encounter_set_data["project"].id}/encounter-set-verification-jobs', json={"date": "2023-10-27"}, headers={"X-CSRFToken": csrf_token})
    assert response.status_code == 202
    owner = UserFactory.create_admin(db_session, username="verification_other_owner")
    other_job = Job(token=uuid4().hex, status="queued", upload_type=jobs.JOB_TYPE, project_id=encounter_set_data["project"].id, uploader_user_id=owner.id)
    db_session.add(other_job)
    db_session.flush()
    with pytest.raises(service.VerificationError) as error:
        jobs.get_job(other_job.token, user_id=user.id)
    assert error.value.status == 404


@pytest.mark.parametrize("payload", [{}, {"date": "2023-10-27", "month": "2023-10"}, {"date": "bad"}, {"month": "2023-13"}, []])
def test_selection_rejects_invalid_request(payload):
    with pytest.raises(service.VerificationError) as error:
        jobs.VerificationRequest.parse(3, payload)
    assert error.value.status == 400


def test_queue_dispatch_failure_is_durable_and_can_be_retried(job_runtime, encounter_set_data, db_session, monkeypatch):
    user = manager(db_session, encounter_set_data, "verification_dispatch_error")
    def unavailable(*args, **kwargs):
        raise RuntimeError("broker unavailable")
    monkeypatch.setattr(jobs, "enqueue_task", unavailable)
    with pytest.raises(service.VerificationError) as error:
        jobs.create_job(selection(encounter_set_data), user_id=user.id)
    assert error.value.status == 503
    result = jobs.latest_job(encounter_set_data["project"].id, user_id=user.id)
    assert result.status == "error" and result.failed == 1
    assert not encounter_set_data["image"].is_reviewed
    monkeypatch.setattr(jobs, "enqueue_task", lambda *args, **kwargs: None)
    retry = jobs.create_job(selection(encounter_set_data), user_id=user.id)
    assert retry.token != result.token and retry.queued == 1


def test_worker_rejects_changed_project_lineage(job_runtime, encounter_set_data, db_session):
    user = manager(db_session, encounter_set_data, "verification_changed_project")
    job = jobs.create_job(selection(encounter_set_data), user_id=user.id)
    encounter_set_data["encounter"].project_id = None
    db_session.flush()
    jobs.process_job(job.token)
    result = jobs.get_job(job.token, user_id=user.id)
    assert result.failed == 1
    assert "no longer in the selected project" in result.errors[0]["message"]
    assert not encounter_set_data["image"].is_reviewed


def test_lab_scoped_manager_cannot_queue_project_wide_verification(job_runtime, encounter_set_data, db_session):
    user = UserFactory.create_ophthalmologist(db_session, username="verification_lab_scoped")
    role = db_session.scalar(select(Role).where(Role.name == "data_manager"))
    db_session.add(ProjectRoleGrant(user_id=user.id, project_id=encounter_set_data["project"].id, role_id=role.id, scope_type="lab_unit", lab_unit_id=encounter_set_data["lab_unit"].id, active=True))
    db_session.flush()
    with pytest.raises(service.VerificationError) as error:
        jobs.create_job(selection(encounter_set_data), user_id=user.id)
    assert error.value.status == 403
    assert not job_runtime


@pytest.mark.parametrize("privilege", ["admin", "project_pi"])
def test_background_actions_render_on_full_and_workspace_pages(job_runtime, auth_client_factory, encounter_set_data, db_session, privilege):
    user = privileged_actor(db_session, encounter_set_data, "verification_render_" + privilege, privilege)
    client = auth_client_factory(user)
    query = {"project_id": encounter_set_data["project"].id, "month": "2023-10", "date": "2023-10-27"}
    for path in ["/uploads/encountersets/browse", "/uploads/encountersets/browse/workspace"]:
        response = client.get(path, query_string=query)
        assert response.status_code == 200
        assert b"encounter-set-verification-jobs" in response.data
        assert b'data-selection=\'{"date": "2023-10-27"}\'' in response.data
        assert b'data-selection=\'{"month": "2023-10"}\'' in response.data
        assert b"data-latest-url=" in response.data
        assert b"This does not run WAI inference." in response.data


def test_sampling_rollup_distinguishes_known_shortage_from_unknown_history():
    import json
    from types import SimpleNamespace
    job = SimpleNamespace(token="sampling-summary", project_id=3, status="done", error=None, items=[SimpleNamespace(state="ok", source_uuid="encounter", detail=json.dumps({"capture_date": "2026-11-30", "outcome": "verified", "sampling": [
        {"requested": 2, "selected": 1, "shortfall": 1, "reason": "candidates_busy"},
        {"requested": 3, "selected": None, "shortfall": None, "reason": "legacy_unattributed"},
    ]}))])
    result = jobs._serialize(job)
    assert result.verified == 1 and result.failed == 0
    assert result.sampling_requested == 2 and result.sampling_selected == 1 and result.sampling_shortfall == 1
    assert result.sampling_unknown == 1 and result.sampling_busy == 1


@pytest.mark.parametrize("code,result", [
    ("dr", "Signs of DR detected. Examples of lesions are highlighted."),
    ("amd", "Signs of AMD detected. Examples of lesions are highlighted."),
    ("glaucoma", "Referable Glaucoma - Referral suggested"),
])
def test_worker_recovers_missing_positive_disease_from_report(
    job_runtime, encounter_set_data, db_session, code, result
):
    from encounter_sets.models import EncounterSetAttachment
    from models import Disease, ProjectReferralDisease

    encounter = encounter_set_data["encounter"]
    db_session.query(EncounterSetAttachment).filter_by(patient_encounter_id=encounter.id).delete(synchronize_session=False)
    disease = Disease(name="Diabetic Retinopathy" if code == "dr" else "Report positive " + code, remidio_ocr_linkage=code)
    db_session.add(disease)
    db_session.flush()
    db_session.add(ProjectReferralDisease(project_id=encounter.project_id, disease_id=disease.id))
    encounter.referral_suggestion = "yes"
    encounter.referral_positive_diseases_json = []
    reports = {code + "_report": {code + "_data": {"result": result}}}
    if code != "glaucoma":
        reports["glaucoma_report"] = {"glaucoma_data": {"result": "No Referable Glaucoma - Re-examine after 12 months"}}
    db_session.add(EncounterSetAttachment(
        patient_encounter_id=encounter.id, asset_kind="pdf",
        original_filename="report.pdf", stored_filename="report.pdf", folder_rel="files/test",
        metadata_json={"ocr": reports, "warning": "Images insufficient for accurate DR screening"},
    ))
    user = manager(db_session, encounter_set_data, "verification_report_" + code)
    from verify_encounter_set.routes import _encounter_set_verification_profile
    from services.encounter_referral_suggestion import effective_referral_positive_diseases

    expected = {disease.name, "Glaucoma"} if code == "glaucoma" else {disease.name}
    profile = _encounter_set_verification_profile(db_session, encounter)
    assert {option["name"] for option in profile["positive_disease_options"] if option["selected"]} == expected
    assert set(effective_referral_positive_diseases(db_session, encounter)) == expected
    assert encounter.referral_positive_diseases_json == []  # Reading the workspace does not save decisions.
    job = jobs.create_job(selection(encounter_set_data), user_id=user.id)
    db_session.flush()
    jobs.process_job(job.token)
    db_session.refresh(encounter)
    result_job = jobs.get_job(job.token, user_id=user.id)
    assert encounter.encounter_verified_status == "verified", result_job.errors
    assert encounter.referral_suggestion == "yes"
    assert set(encounter.referral_positive_diseases_json) == ({disease.name, "Glaucoma"} if code == "glaucoma" else {disease.name})


def test_worker_requires_referral_yes_or_no(job_runtime, encounter_set_data, db_session):
    from encounter_sets.models import EncounterSetAttachment

    encounter = encounter_set_data["encounter"]
    db_session.query(EncounterSetAttachment).filter_by(patient_encounter_id=encounter.id).delete(synchronize_session=False)
    encounter.referral_suggestion = "missing"
    user = manager(db_session, encounter_set_data, "verification_missing_referral")
    job = jobs.create_job(selection(encounter_set_data), user_id=user.id)
    jobs.process_job(job.token)
    result = jobs.get_job(job.token, user_id=user.id)
    assert result.failed == 1
    assert "Referral Yes/No is missing" in result.errors[0]["message"]
    db_session.refresh(encounter)
    assert encounter.encounter_verified_status != "verified"
    assert not encounter_set_data["image"].is_reviewed


@pytest.mark.parametrize("has_result", [True, False])
def test_pending_ocr_recovers_completed_report_missing_referral(
    job_runtime, auth_client_factory, encounter_set_data, db_session, csrf_token, monkeypatch, has_result
):
    from celery_tasks.tasks.encounter_set_tasks import process_encounter_set_attachment_pdf_ocr_task

    encounter = encounter_set_data["encounter"]
    encounter.referral_suggestion = "missing"
    attachment = encounter_set_data["attachment"]
    attachment.metadata_json = {
        "remidio_report_id": 42, "remidio_report_type": "aiReport",
        "ocr": {"status": "completed", **({"dr_report": {"dr_data": {"result": "No signs of DR detected."}}} if has_result else {})},
    }
    user = manager(db_session, encounter_set_data, "ocr_recovery_" + str(has_result))
    queued = []
    monkeypatch.setattr(process_encounter_set_attachment_pdf_ocr_task, "apply_async", lambda **kwargs: queued.append(kwargs))
    client = auth_client_factory(user)
    url = f"/api/remidio/projects/{encounter.project_id}/encounter-set-attachment-ocr/pending"
    response = client.post(url, json={}, headers={"X-CSRFToken": csrf_token})
    assert response.status_code == 200, response.json
    assert response.json["data"]["newly_queued_count"] == (0 if has_result else 1)
    assert len(queued) == (0 if has_result else 1)
    db_session.refresh(encounter)
    assert encounter.referral_suggestion == ("no" if has_result else "missing")


@pytest.mark.parametrize("referral", ["missing", "yes"])
def test_pending_ocr_reruns_flag_positive_without_positive_disease(
    job_runtime, auth_client_factory, encounter_set_data, db_session, csrf_token, monkeypatch, referral
):
    from celery_tasks.tasks.encounter_set_tasks import process_encounter_set_attachment_pdf_ocr_task

    encounter = encounter_set_data["encounter"]
    encounter.referral_suggestion = referral
    encounter.referral_positive_diseases_json = []
    attachment = encounter_set_data["attachment"]
    attachment.metadata_json = {
        "remidio_report_id": 42, "remidio_report_type": "aiReport",
        "ai_suggested_refer": True, "gma_suggested_refer": True,
        "ocr": {"status": "completed", "glaucoma_report": {"glaucoma_data": {
            "result": "No Referable Glaucoma - Re-examine after 12 months",
        }}},
    }
    user = manager(db_session, encounter_set_data, "ocr_flag_recovery_" + referral)
    queued = []
    monkeypatch.setattr(process_encounter_set_attachment_pdf_ocr_task, "apply_async", lambda **kwargs: queued.append(kwargs))
    client = auth_client_factory(user)
    url = f"/api/remidio/projects/{encounter.project_id}/encounter-set-attachment-ocr/pending"
    assert client.get(url).json["data"]["pending_count"] == 1
    response = client.post(url, json={}, headers={"X-CSRFToken": csrf_token})
    assert response.status_code == 200, response.json
    assert response.json["data"]["newly_queued_count"] == 1
    assert queued[0]["args"] == [attachment.id]
    db_session.refresh(attachment)
    db_session.refresh(encounter)
    assert attachment.metadata_json["ocr"]["status"] == "queued"
    assert encounter.referral_suggestion == "yes"
    assert encounter.referral_positive_diseases_json == []
    repeated = client.post(url, json={}, headers={"X-CSRFToken": csrf_token})
    assert repeated.json["data"]["newly_queued_count"] == 0
    assert len(queued) == 1
