from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from auth.utils import utcnow
from encounter_sets.exclusion import (
    ExclusionConflict,
    ExclusionValidationError,
    approve_request,
    decline_request,
    list_requests,
    request_exclusion_from_workbench,
)
from encounter_sets.exclusion import files as exclusion_files
from encounter_sets.exclusion.models import EncounterExclusionRequest
from grading.workbench.errors import NoEligibleWork, WorkbenchError
from grading.workbench.models import GradingWorkbenchSession, GradingWorkbenchSessionTarget
from grading.workbench.package_workflow import package_open_for_new_work_clause
from grading.workbench.sessions import issue_token
from models import EncounterSetGradingPackage, Notification, PatientEncounters
from tests.helpers.factories import UserFactory
from tests.unit.grading.test_workbench_package_recovery import _package_fixture


@pytest.fixture(autouse=True)
def files_root(tmp_path, monkeypatch):
    monkeypatch.setattr(exclusion_files, "BASE_DIR", tmp_path)
    return tmp_path


def _setup(db, core_test_data):
    package, image_task, set_task, _labels, users = _package_fixture(db, core_test_data)
    encounter = db.get(PatientEncounters, package.patient_encounter_id)
    encounter.is_set_based = True
    lab = db.merge(core_test_data["lab_unit"])
    manager = UserFactory.create_by_role(db, "data_manager", username=f"req_dm_{package.id}", lab_units=[lab])
    raw, token_hash = issue_token()
    now = utcnow()
    session = GradingWorkbenchSession(
        user_id=users["resident"].id, role_slot="resident", workflow="package", status="active",
        encounter_set_package_id=package.id, root_task_id=image_task.id, token_hash=token_hash,
        configuration_snapshot_json={}, configuration_fingerprint="f" * 64,
        idle_expires_at=now + timedelta(hours=1), absolute_expires_at=now + timedelta(hours=8),
    )
    db.add(session)
    db.flush()
    for order, task in enumerate((image_task, set_task)):
        db.add(GradingWorkbenchSessionTarget(session_id=session.id, task_id=task.id, role_slot="resident",
                                             target_order=order, acquired_task_state=task.state))
    db.flush()
    return package, encounter, session, raw, users, manager


def _open_for(db, package, user_id):
    return db.scalar(
        select(EncounterSetGradingPackage.id).where(
            EncounterSetGradingPackage.id == package.id,
            package_open_for_new_work_clause(EncounterSetGradingPackage, role_slot="resident", user_id=user_id),
        )
    )


def _request(db, session, raw, user, reason="Images from different people"):
    return request_exclusion_from_workbench(
        db, session_uuid=session.uuid, user_id=user.id, raw_token=raw, token_generation=1, reason=reason,
    )


def test_grader_request_pauses_package_and_notifies_reviewers(db_session, core_test_data):
    package, encounter, session, raw, users, manager = _setup(db_session, core_test_data)
    other = users["other"]
    assert _open_for(db_session, package, other.id) == package.id

    dto, notified = _request(db_session, session, raw, users["resident"])

    assert "encounter" not in " ".join(dto.to_dict())  # grader DTO never names the encounter
    assert dto.status == "pending" and not dto.already_pending
    db_session.refresh(session)
    assert session.status != "active"
    assert _open_for(db_session, package, other.id) is None
    from grading.workbench.acquisition import acquire_package

    with pytest.raises(NoEligibleWork):
        acquire_package(db_session, user_id=other.id, package_uuid=package.uuid, role_slot="resident")
    assert manager.id in notified
    note = db_session.scalar(select(Notification).where(Notification.recipient_user_id == manager.id))
    assert note is not None and str(encounter.id) in note.message
    assert [r.encounter_id for r in list_requests(db_session, user=manager)] == [encounter.id]


def test_decline_unpauses_and_notifies_grader(db_session, core_test_data):
    package, encounter, session, raw, users, manager = _setup(db_session, core_test_data)
    dto, _ = _request(db_session, session, raw, users["resident"])

    with pytest.raises(ExclusionValidationError):
        decline_request(db_session, user=manager, request_uuid=dto.uuid, note=" ")
    result, notified = decline_request(db_session, user=manager, request_uuid=dto.uuid, note="Same patient, different angle")

    assert result.status == "declined" and notified == [users["resident"].id]
    assert _open_for(db_session, package, users["other"].id) == package.id
    with pytest.raises(ExclusionConflict):
        decline_request(db_session, user=manager, request_uuid=dto.uuid, note="again")


def test_approve_excludes_encounter_and_links_request(db_session, core_test_data):
    package, encounter, session, raw, users, manager = _setup(db_session, core_test_data)
    encounter_id = encounter.id
    dto, _ = _request(db_session, session, raw, users["resident"])

    result, notified = approve_request(db_session, user=manager, request_uuid=dto.uuid, note="Confirmed mixed patients")

    db_session.expire_all()
    assert db_session.get(PatientEncounters, encounter_id) is None
    assert result.status == "approved" and result.exclusion_uuid
    assert result.review_note == "Confirmed mixed patients"
    assert notified == [users["resident"].id]
    # The request outlives the archived encounter and package.
    row = db_session.scalar(select(EncounterExclusionRequest).where(EncounterExclusionRequest.uuid == dto.uuid))
    assert row.status == "approved" and row.exclusion_id is not None


def test_direct_exclusion_resolves_pending_request(db_session, core_test_data, admin_user):
    from encounter_sets.exclusion import exclude_encounter

    package, encounter, session, raw, users, manager = _setup(db_session, core_test_data)
    dto, _ = _request(db_session, session, raw, users["resident"])
    exclude_encounter(db_session, user=admin_user, encounter_uuid=encounter.uuid, reason="Direct")
    row = db_session.scalar(select(EncounterExclusionRequest).where(EncounterExclusionRequest.uuid == dto.uuid))
    assert row.status == "approved" and row.exclusion_id is not None


def test_stale_token_creates_nothing(db_session, core_test_data):
    package, encounter, session, raw, users, manager = _setup(db_session, core_test_data)
    nested = db_session.begin_nested()
    with pytest.raises(WorkbenchError):
        request_exclusion_from_workbench(
            db_session, session_uuid=session.uuid, user_id=users["resident"].id,
            raw_token="wrong", token_generation=1, reason="x",
        )
    nested.rollback()
    assert db_session.scalar(select(EncounterExclusionRequest.id)) is None
    with pytest.raises(ExclusionValidationError):
        _request(db_session, session, raw, users["resident"], reason="  ")


def test_second_request_on_same_set_reuses_pending(db_session, core_test_data):
    package, encounter, session, raw, users, manager = _setup(db_session, core_test_data)
    first, _ = _request(db_session, session, raw, users["resident"])
    raw2, hash2 = issue_token()
    now = utcnow()
    session2 = GradingWorkbenchSession(
        user_id=users["resident2"].id, role_slot="resident2", workflow="package", status="active",
        encounter_set_package_id=package.id, token_hash=hash2, configuration_snapshot_json={},
        configuration_fingerprint="f" * 64, idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=8),
    )
    db_session.add(session2)
    db_session.flush()
    second, notified = _request(db_session, session2, raw2, users["resident2"])
    assert second.uuid == first.uuid and second.already_pending and notified == []


def test_reviewer_api_lists_and_declines(db_session, core_test_data, authenticated_client, make_request_with_auth):
    package, encounter, session, raw, users, manager = _setup(db_session, core_test_data)
    dto, _ = _request(db_session, session, raw, users["resident"])

    listing = authenticated_client.get("/api/encounter-set-exclusion-requests")
    assert listing.status_code == 200
    assert dto.uuid in [r["uuid"] for r in listing.get_json()["requests"]]
    page = authenticated_client.get("/verify_encounter_set/exclusions")
    assert page.status_code == 200 and b"Exclusion requests from graders" in page.data
    assert b"js/htmx.min.js" in page.data

    declined = make_request_with_auth(
        "POST", f"/api/encounter-set-exclusion-requests/{dto.uuid}/decline",
        headers={"HX-Request": "true", "HX-Prompt": "Looks like one patient"},
    )
    assert declined.status_code == 200, declined.get_data(as_text=True)
    assert declined.get_json()["request"]["status"] == "declined"
