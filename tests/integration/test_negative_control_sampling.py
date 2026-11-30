"""Quota, retry and contention regressions for real grading-task allocation."""
from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import select

from encounter_sets.grading_policy import EncounterSetPackagePolicyDTO, EncounterSetScopePolicyDTO
from encounter_sets.verification import task_service as rules
from encounter_sets.verification.sampling import allocate_controls, KEY
from models import Disease, EncounterSetGradingPackage, EncounterSetImage, GradingTask, PatientEncounters
from tests.integration.test_verify_encounter_set_routes import encounter_set_data  # noqa: F401


@pytest.fixture
def sampling(client, encounter_set_data, db_session):
    data = encounter_set_data
    disease = db_session.scalar(select(Disease).where(Disease.name == "Glaucoma"))
    policy = EncounterSetPackagePolicyDTO(config_id=None, name="Control regression", code="control_regression", applicability="always", grading_mode="unified", policy_revision=1, root_scope_disease_id=None, scopes=(EncounterSetScopePolicyDTO(scope_disease_id=None, image_grading_scheme_ids=(disease.id,), encounter_grading_scheme_id=disease.id, parent_scope_disease_id=None, link_role="unified"),), image_scheme_policies={disease.id: "positive_plus_negative_controls"}, image_scheme_negative_controls_per_positive={disease.id: 2}, image_scheme_metadata_rules={}, source="profile_package")
    config = rules._policy_config(db_session, policy, encounter_set_type=data["encounter_set_type"])
    positive = data["encounter"]
    positive.encounter_verified_status = "verified"
    positive.referral_suggestion = "yes"
    positive.referral_positive_diseases_json = ["Glaucoma"]
    package = rules._get_or_create_runtime_package(db_session, positive, deepcopy(config))
    db_session.flush()
    return data, disease, config, positive, package


def candidate(db, data, *, negative=True, gradable=True):
    positive = data["encounter"]
    row = PatientEncounters(uuid=str(uuid4()), name="Sampling test", patient_id=uuid4().hex[:15], is_set_based=True, encounter_verified_status="verified", project_id=positive.project_id, lab_unit_id=positive.lab_unit_id, upload_profile_id=positive.upload_profile_id, capture_date=positive.capture_date, capture_date_dt=positive.capture_date_dt, referral_suggestion="no" if negative else "yes", referral_positive_diseases_json=[] if negative else ["Glaucoma"])
    db.add(row)
    db.flush()
    image = EncounterSetImage(uuid=str(uuid4()), patient_encounter_id=row.id, spatial_position=1, original_filename="control.jpg", folder_rel="test", hospital_id=data["image"].hospital_id, asset_kind="clinical_image", creates_task=True, visible_to_grader=True, is_reviewed=True, is_not_gradable=not gradable, metadata_json={"laterality": "right"})
    db.add(image)
    db.flush()
    return row


def allocate(db, state, **kwargs):
    data, disease, config, positive, package = state
    return allocate_controls(db, positive_encounter=positive, disease_id=disease.id, package_config=deepcopy(config), controls_per_positive=2, **kwargs)


def test_fills_quota_despite_many_rejected_candidates(sampling, db_session, monkeypatch):
    data, disease, config, positive, package = sampling
    for _ in range(16):
        candidate(db_session, data, negative=False)
    wanted = {candidate(db_session, data).id for _ in range(2)}
    # Deterministic ordering puts all rejected candidates before the valid ones;
    # the previous fixed limit of ratio*4 would never inspect the valid rows.
    monkeypatch.setattr("encounter_sets.verification.sampling.func.random", lambda: PatientEncounters.id)
    result = allocate(db_session, sampling)
    assert result.selected == 2 and result.shortfall == 0 and result.reason == "complete"
    assigned = package.metadata_json[KEY]["by_disease"][str(disease.id)]
    assert set(assigned["control_encounter_ids"]) == wanted
    for control_id in assigned["control_package_ids"]:
        control = db_session.get(EncounterSetGradingPackage, control_id)
        assert control.metadata_json["negative_control_assignment"]["positive_package_id"] == package.id
        assert len(control.tasks) == 2


def test_repeated_call_does_not_allocate_another_full_quota(sampling, db_session):
    for _ in range(6):
        candidate(db_session, sampling[0])
    first = allocate(db_session, sampling)
    before = db_session.query(GradingTask).count()
    second = allocate(db_session, sampling)
    assert first.selected == second.selected == 2
    assert second.created_records == 0
    assert db_session.query(GradingTask).count() == before


def test_actual_shortage_is_reported_and_only_deficit_is_topped_up(sampling, db_session):
    first_candidate = candidate(db_session, sampling[0])
    first = allocate(db_session, sampling)
    assert (first.selected, first.shortfall, first.reason) == (1, 1, "candidate_pool_exhausted")
    second_candidate = candidate(db_session, sampling[0])
    second = allocate(db_session, sampling)
    assert (second.selected, second.shortfall) == (2, 0)
    ledger = sampling[4].metadata_json[KEY]["by_disease"][str(sampling[1].id)]
    assert set(ledger["control_encounter_ids"]) == {first_candidate.id, second_candidate.id}
    assert second.created_records == 3  # one new package, image task and encounter task


def test_profile_ratio_changes_do_not_rewrite_an_existing_allocation(sampling, db_session):
    for _ in range(5):
        candidate(db_session, sampling[0])
    assert allocate(db_session, sampling).requested == 2
    changed = deepcopy(sampling[2])
    changed["image_scheme_negative_controls_per_positive"][sampling[1].id] = 3
    result = allocate_controls(db_session, positive_encounter=sampling[3], disease_id=sampling[1].id, package_config=changed, controls_per_positive=3)
    assert result.requested == result.selected == 2
    assert result.created_records == 0


def test_historical_package_without_assignment_provenance_is_not_resampled(sampling, db_session):
    package = sampling[4]
    package.metadata_json = {"source": "profile_package"}
    db_session.flush()
    for _ in range(3):
        candidate(db_session, sampling[0])
    result = allocate(db_session, sampling)
    assert result.reason == "legacy_unattributed"
    assert result.selected is None and result.shortfall is None
    assert result.created_records == 0
    assert db_session.query(GradingTask).count() == 0


def test_locked_candidates_are_reported_and_can_be_retried(sampling, db_session, monkeypatch):
    from sqlalchemy.orm import Query
    ids = {candidate(db_session, sampling[0]).id for _ in range(2)}
    original = Query.first
    def lock_busy(query):
        if query.column_descriptions[0].get("entity") is PatientEncounters and query._for_update_arg is not None:
            return None
        return original(query)
    monkeypatch.setattr(Query, "first", lock_busy)
    busy = allocate(db_session, sampling)
    assert (busy.selected, busy.shortfall, busy.reason) == (0, 2, "candidates_busy")
    monkeypatch.setattr(Query, "first", original)
    retry = allocate(db_session, sampling)
    assert retry.selected == 2
    assert set(sampling[4].metadata_json[KEY]["by_disease"][str(sampling[1].id)]["control_encounter_ids"]) == ids


def test_child_disease_positive_creates_complete_linked_control_package(sampling, db_session):
    data, disease, config, positive, unused_package = sampling
    dr = db_session.scalar(select(Disease).where(Disease.name == "DR"))
    dme = db_session.scalar(select(Disease).where(Disease.name == "DME"))
    dr_set = Disease(name="Sampling DR set " + uuid4().hex[:8], grading_scope="encounter")
    dme_set = Disease(name="Sampling DME set " + uuid4().hex[:8], grading_scope="encounter")
    db_session.add_all([dr_set, dme_set]); db_session.flush()
    policy = EncounterSetPackagePolicyDTO(config_id=None, name="Linked control", code="linked_control", applicability="always", grading_mode="disease_specific", policy_revision=1, root_scope_disease_id=dr.id, scopes=(EncounterSetScopePolicyDTO(scope_disease_id=dr.id, image_grading_scheme_ids=(dr.id,), encounter_grading_scheme_id=dr_set.id, parent_scope_disease_id=None, link_role="root"), EncounterSetScopePolicyDTO(scope_disease_id=dme.id, image_grading_scheme_ids=(dme.id,), encounter_grading_scheme_id=dme_set.id, parent_scope_disease_id=dr.id, link_role="linked")), image_scheme_policies={dr.id: "positive_plus_negative_controls", dme.id: "positive_plus_negative_controls"}, image_scheme_negative_controls_per_positive={dr.id: 2, dme.id: 2}, image_scheme_metadata_rules={}, source="profile_package")
    linked = rules._policy_config(db_session, policy, encounter_set_type=data["encounter_set_type"])
    positive.referral_positive_diseases_json = ["DME"]
    package = rules._get_or_create_runtime_package(db_session, positive, deepcopy(linked))
    negative = candidate(db_session, data)
    result = allocate_controls(db_session, positive_encounter=positive, disease_id=dme.id, package_config=linked, controls_per_positive=2)
    assert result.selected == 1
    control = db_session.scalar(select(EncounterSetGradingPackage).where(EncounterSetGradingPackage.patient_encounter_id == negative.id, EncounterSetGradingPackage.code == linked["code"]))
    assert {(task.disease_id, task.grading_target_level) for task in control.tasks} == {(dr.id, "image"), (dme.id, "image"), (dr_set.id, "encounter"), (dme_set.id, "encounter")}


def test_another_positive_does_not_reuse_a_claimed_control(sampling, db_session):
    data, disease, config, positive, package = sampling
    for _ in range(3):
        candidate(db_session, data)
    first = allocate(db_session, sampling)
    first_ids = set(package.metadata_json[KEY]["by_disease"][str(disease.id)]["control_encounter_ids"])
    second_positive = candidate(db_session, data, negative=False)
    second_package = rules._get_or_create_runtime_package(db_session, second_positive, deepcopy(config))
    second = allocate_controls(db_session, positive_encounter=second_positive, disease_id=disease.id, package_config=deepcopy(config), controls_per_positive=2)
    second_ids = set(second_package.metadata_json[KEY]["by_disease"][str(disease.id)]["control_encounter_ids"])
    assert first.selected == 2 and second.selected == 1
    assert not first_ids & second_ids


def test_frozen_quota_applies_even_before_first_allocation(sampling, db_session):
    for _ in range(4):
        candidate(db_session, sampling[0])
    result = allocate_controls(db_session, positive_encounter=sampling[3], disease_id=sampling[1].id, package_config=sampling[2], controls_per_positive=3)
    assert result.requested == result.selected == 2


def test_positive_package_rebuild_preserves_prior_assignments(sampling, db_session):
    from encounter_sets.verification.sampling import preserve_sampling_history
    for _ in range(5):
        candidate(db_session, sampling[0])
    first = allocate(db_session, sampling)
    old_package_id = sampling[4].id
    preserve_sampling_history(sampling[3], [sampling[4]])
    db_session.delete(sampling[4]); db_session.flush()
    new_package = rules._get_or_create_runtime_package(db_session, sampling[3], deepcopy(sampling[2]))
    assert new_package.id != old_package_id
    result = allocate(db_session, sampling)
    assert result.requested == result.selected == first.selected == 2
    assert result.created_records == 0


def test_deleted_control_is_flagged_and_its_claim_is_not_reused(sampling, db_session):
    for _ in range(3):
        candidate(db_session, sampling[0])
    first = allocate(db_session, sampling)
    ledger = sampling[4].metadata_json[KEY]["by_disease"][str(sampling[1].id)]
    for control_id in ledger["control_package_ids"]:
        db_session.delete(db_session.get(EncounterSetGradingPackage, control_id))
    db_session.flush()
    result = allocate(db_session, sampling)
    assert result.reason == "assignment_needs_review" and result.selected is None
    assert result.created_records == 0
    other = candidate(db_session, sampling[0], negative=False)
    rules._get_or_create_runtime_package(db_session, other, deepcopy(sampling[2]))
    result = allocate_controls(db_session, positive_encounter=other, disease_id=sampling[1].id, package_config=sampling[2], controls_per_positive=2)
    assert result.selected == 1


def test_retry_control_uses_positive_frozen_policy_snapshot(sampling, db_session):
    negative = candidate(db_session, sampling[0])
    changed = deepcopy(sampling[2])
    changed["policy_snapshot"]["package"]["image_scheme_negative_controls_per_positive"] = {str(sampling[1].id): 3}
    rules._restore_frozen_runtime_config(sampling[4], changed)
    result = allocate_controls(db_session, positive_encounter=sampling[3], disease_id=sampling[1].id, package_config=changed, controls_per_positive=3)
    control = db_session.query(EncounterSetGradingPackage).filter_by(patient_encounter_id=negative.id, code=changed["code"]).one()
    frozen = control.policy_snapshot_json["package"]["image_scheme_negative_controls_per_positive"]
    assert frozen.get(str(sampling[1].id), frozen.get(sampling[1].id)) == 2
    assert result.requested == 2
