"""PostgreSQL transactions must serialize retries and skip another allocator's claims."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date
import importlib.util
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy.orm import sessionmaker

from encounter_sets.grading_policy import EncounterSetPackagePolicyDTO, EncounterSetScopePolicyDTO
from encounter_sets.verification import task_service as rules
from encounter_sets.verification.sampling import allocate_controls, KEY
from encounter_set_types.models import EncounterSetType
from models import Disease, EncounterSetGradingPackage, EncounterSetImage, GradingTask, Hospital, LabUnit, PatientEncounters, Project
from project_configuration.models import ProjectLabUnit
from upload_profiles.models import UploadProfile, UploadProfileEncounterSetType


@pytest.fixture
def independent_transactions(test_engine):
    # The normal pytest helper deliberately shares one uncommitted session.
    # Load the same project transaction helper with a test-db factory so these
    # tests can exercise real independent PostgreSQL locks and commits.
    assert "test" in test_engine.url.database.lower()
    spec = importlib.util.spec_from_file_location("sampling_test_transactions", Path("db_transaction_manager.py"))
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    helper.DbSession = sessionmaker(bind=test_engine, expire_on_commit=False)
    suffix = uuid4().hex[:10]
    with helper.transaction_scope() as db:
        hospital = Hospital(name="sampling-lock-" + suffix)
        db.add(hospital); db.flush()
        lab = LabUnit(name="sampling-lock", hospital_id=hospital.id)
        project = Project(title="sampling-lock-" + suffix, code="sl" + suffix, active=True)
        disease = Disease(name="sampling-lock-" + suffix, grading_scope="image", remidio_ocr_linkage="none")
        est = EncounterSetType(name="sampling-lock-" + suffix, code="sl" + suffix, active=True)
        profile = UploadProfile(name="sampling-lock-" + suffix, active=True)
        db.add_all([lab, project, disease, est, profile]); db.flush()
        db.add(ProjectLabUnit(project_id=project.id, lab_unit_id=lab.id, active=True))
        db.add(UploadProfileEncounterSetType(upload_profile_id=profile.id, encounter_set_type_id=est.id, encounter_grading_scheme_id=disease.id, default_image_grading_scheme_id=disease.id, active=True))
        policy = EncounterSetPackagePolicyDTO(config_id=None, name="Lock sampling", code="lock_sampling", applicability="always", grading_mode="unified", policy_revision=1, root_scope_disease_id=None, scopes=(EncounterSetScopePolicyDTO(scope_disease_id=None, image_grading_scheme_ids=(disease.id,), encounter_grading_scheme_id=disease.id, parent_scope_disease_id=None, link_role="unified"),), image_scheme_policies={disease.id: "positive_plus_negative_controls"}, image_scheme_negative_controls_per_positive={disease.id: 2}, image_scheme_metadata_rules={}, source="profile_package")
        config = rules._policy_config(db, policy, encounter_set_type=est)
        positive_ids = []
        for index in range(6):
            row = PatientEncounters(uuid=str(uuid4()), name="Lock test", capture_date="2026-11-30", capture_date_dt=date(2026, 11, 30), patient_id=f"lock-{suffix}-{index}", is_set_based=True, encounter_verified_status="verified", project_id=project.id, lab_unit_id=lab.id, upload_profile_id=profile.id, referral_suggestion="yes" if index < 2 else "no", referral_positive_diseases_json=[disease.name] if index < 2 else [])
            db.add(row); db.flush()
            db.add(EncounterSetImage(uuid=str(uuid4()), patient_encounter_id=row.id, spatial_position=1, original_filename="lock.jpg", folder_rel="test", hospital_id=hospital.id, is_reviewed=True, asset_kind="clinical_image", creates_task=True, visible_to_grader=True))
            if index < 2:
                rules._get_or_create_runtime_package(db, row, deepcopy(config))
                positive_ids.append(row.id)
        ids = (project.id, lab.id, hospital.id, profile.id, est.id, disease.id)
    try:
        yield helper.transaction_scope, positive_ids, disease.id, config
    finally:
        with helper.transaction_scope() as db:
            project_id, lab_id, hospital_id, profile_id, est_id, disease_id = ids
            encounter_ids = [row.id for row in db.query(PatientEncounters).filter_by(project_id=project_id)]
            db.query(GradingTask).filter_by(project_id=project_id).delete(synchronize_session=False)
            db.query(EncounterSetGradingPackage).filter(EncounterSetGradingPackage.patient_encounter_id.in_(encounter_ids)).delete(synchronize_session=False)
            db.query(EncounterSetImage).filter(EncounterSetImage.patient_encounter_id.in_(encounter_ids)).delete(synchronize_session=False)
            db.query(PatientEncounters).filter_by(project_id=project_id).delete(synchronize_session=False)
            db.query(ProjectLabUnit).filter_by(project_id=project_id).delete(synchronize_session=False)
            db.query(UploadProfileEncounterSetType).filter_by(upload_profile_id=profile_id).delete(synchronize_session=False)
            db.query(UploadProfile).filter_by(id=profile_id).delete(synchronize_session=False)
            db.query(EncounterSetType).filter_by(id=est_id).delete(synchronize_session=False)
            db.query(Disease).filter_by(id=disease_id).delete(synchronize_session=False)
            db.query(Project).filter_by(id=project_id).delete(synchronize_session=False)
            db.query(LabUnit).filter_by(id=lab_id).delete(synchronize_session=False)
            db.query(Hospital).filter_by(id=hospital_id).delete(synchronize_session=False)


def _allocate(db, positive_id, disease_id, config):
    return allocate_controls(db, positive_encounter=db.get(PatientEncounters, positive_id), disease_id=disease_id, package_config=deepcopy(config), controls_per_positive=2)


def test_concurrent_positives_do_not_share_controls(independent_transactions):
    transaction, positives, disease, config = independent_transactions
    held = Event(); release = Event()
    def first():
        with transaction() as db:
            result = _allocate(db, positives[0], disease, config)
            package = db.get(EncounterSetGradingPackage, result.positive_package_id)
            selected = set(package.metadata_json[KEY]["by_disease"][str(disease)]["control_encounter_ids"])
            held.set()
            assert release.wait(10)
            return result, selected
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(first)
        try:
            assert held.wait(10)
            with transaction() as db:
                second = _allocate(db, positives[1], disease, config)
                package = db.get(EncounterSetGradingPackage, second.positive_package_id)
                second_ids = set(package.metadata_json[KEY]["by_disease"][str(disease)]["control_encounter_ids"])
            assert second.selected == 2
        finally:
            release.set()
        result, first_ids = future.result(timeout=10)
    assert result.selected == 2
    assert not first_ids & second_ids


def test_concurrent_retries_of_same_positive_allocate_once(independent_transactions):
    transaction, positives, disease, config = independent_transactions
    held = Event(); release = Event(); started = Event(); finished = Event()
    def first():
        with transaction() as db:
            result = _allocate(db, positives[0], disease, config)
            held.set()
            assert release.wait(10)
            return result
    def second():
        with transaction() as db:
            started.set()
            result = _allocate(db, positives[0], disease, config)
            finished.set()
            return result
    with ThreadPoolExecutor(max_workers=2) as pool:
        original = pool.submit(first)
        try:
            assert held.wait(10)
            retry = pool.submit(second)
            assert started.wait(10)
            assert not finished.wait(0.2), "retry should wait for the positive's transaction"
        finally:
            release.set()
        a, b = original.result(timeout=10), retry.result(timeout=10)
    assert a.selected == b.selected == 2
    assert b.created_records == 0
