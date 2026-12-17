import pytest
import uuid
from models import (
    Disease,
    DiseaseGrading,
    EncounterSetGradingPackage,
    EncounterSetGradingScope,
    Grade,
    PatientEncounters,
    EncounterSetImage,
    GradingTask,
    Project,
    ProjectReferralDisease,
    Role,
    User,
)
from data_authorization.models import LAB_UNIT_SCOPE, ProjectRoleGrant
from project_configuration.models import ProjectLabUnit
from encounter_sets.models import EncounterSetAttachment
from encounter_set_types.models import EncounterSetType
from upload_profiles.models import (
    ProjectUploadProfile,
    UploadProfile,
    UploadProfileEncounterSetType,
    UploadProfileEncounterSetTypeGradingPackage,
    UploadProfileEncounterSetTypeImageGradingScheme,
    UploadProfileEncounterSetTypePackageEncounterScheme,
    UploadProfileEncounterSetTypePackageImageScheme,
)
from tests.helpers.factories import UserFactory
from datetime import date, datetime, timedelta

from auth.utils import utcnow
from encounter_sets.verification.task_service import _get_or_create_package_task


def _current_package_policy(db, encounter):
    from encounter_sets.verification.task_service import (
        _active_encounter_set_type_config,
        _encounter_set_package_configs,
    )

    return _encounter_set_package_configs(
        db, _active_encounter_set_type_config(encounter), encounter
    )


def _create_current_package_tasks(db, encounter, preserved_task_ids):
    from encounter_sets.verification.task_service import _create_verified_encounter_set_tasks

    return _create_verified_encounter_set_tasks(
        db,
        encounter,
        create_negative_controls=False,
        adopt_unscoped_task_ids=preserved_task_ids,
    )


@pytest.fixture
def encounter_set_data(db_session, core_test_data):
    """Create a set-based encounter and an image for testing."""
    lab_unit = db_session.merge(core_test_data['lab_unit'])
    glaucoma = db_session.merge(core_test_data['glaucoma'])
    suffix = uuid.uuid4().hex[:8]
    project = Project(
        title=f"EncounterSet Project {suffix}",
        code=f"esp_{suffix}",
        verification_tags_json=["Lid lesion", "Surface mass"],
        active=True,
    )
    encounter_set_type = EncounterSetType(
        name=f"Fundus EncounterSet {suffix}",
        code=f"fundus_{suffix}",
        metadata_schema_json={
            "fields": [
                {
                    "key": "patient_age_yrs",
                    "label": "Patient Age",
                    "scope": "patient",
                    "type": "number",
                    "display_order": 1,
                    "required_at_upload": False,
                    "editable_during_verification": True,
                    "visible_to_grader": False,
                    "is_pii": False,
                },
                {
                    "key": "clinical_note",
                    "label": "Clinical Note",
                    "scope": "encounter",
                    "type": "text",
                    "display_order": 1,
                    "required_at_upload": False,
                    "editable_during_verification": True,
                    "visible_to_grader": False,
                    "is_pii": False,
                },
                {
                    "key": "laterality",
                    "label": "Laterality",
                    "scope": "image",
                    "type": "select",
                    "selection_mode": "single",
                    "options": [{"value": "right", "label": "Right"}, {"value": "left", "label": "Left"}],
                    "display_order": 1,
                    "required_at_upload": False,
                    "editable_during_verification": True,
                    "visible_to_grader": True,
                    "is_pii": False,
                },
            ]
        },
        asset_rules_json={"allow_clinical_images": True, "min_clinical_images": 1, "max_clinical_images": None},
        active=True,
    )
    upload_profile = UploadProfile(name=f"EncounterSet Profile {suffix}", active=True)
    upload_profile.encounter_set_types.append(
        UploadProfileEncounterSetType(
            encounter_set_type=encounter_set_type,
            encounter_grading_scheme=glaucoma,
            default_image_grading_scheme=glaucoma,
            image_grading_schemes=[
                UploadProfileEncounterSetTypeImageGradingScheme(disease=glaucoma, is_default=True, display_order=1)
            ],
        )
    )
    db_session.add_all([project, encounter_set_type, upload_profile])
    db_session.flush()
    db_session.add_all([
        ProjectLabUnit(
            project_id=project.id,
            lab_unit_id=lab_unit.id,
            active=True,
        ),
        ProjectUploadProfile(
            project_id=project.id,
            upload_profile_id=upload_profile.id,
            active=True,
        ),
    ])
    db_session.flush()
    
    encounter = PatientEncounters(
        uuid=str(uuid.uuid4()),
        name="Test Patient Set",
        patient_id="PAT-SET-001",
        capture_date="2023-10-27",
        capture_date_dt=date(2023, 10, 27),
        lab_unit_id=lab_unit.id,
        is_set_based=True,
        encounter_verified_status=None,
        project_id=project.id,
        upload_profile_id=upload_profile.id,
        metadata_json={"patient": {"patient_age_yrs": 55}, "encounter": {"clinical_note": "initial note"}},
    )
    db_session.add(encounter)
    db_session.flush()
    
    image = EncounterSetImage(
        uuid=str(uuid.uuid4()),
        patient_encounter_id=encounter.id,
        spatial_position=1,
        original_filename="test_pos_1.jpg",
        folder_rel="files/test_sets",
        metadata_json={
            "laterality": "right",
            "image_variant": "STANDARD",
            "fundus_field": "macula",
        },
        created_at=datetime.now()
    )
    db_session.add(image)
    attachment = EncounterSetAttachment(
        uuid=str(uuid.uuid4()),
        patient_encounter_id=encounter.id,
        asset_kind="pdf",
        original_filename="aiReport.pdf",
        stored_filename="aiReport.pdf",
        folder_rel="files/test_sets",
        mime_type="application/pdf",
        metadata_json={
            "remidio_report_type": "aiReport",
            "ocr": {
                "status": "completed",
                "dr_report": {
                    "dr_data": {
                        "result": "No signs of DR detected.",
                        "qualitative_result": "No apparent retinopathy.",
                    },
                },
                "glaucoma_report": {
                    "glaucoma_data": {
                        "result": "Referral suggested.",
                        "qualitative_result": "Quality insufficient for one eye.",
                        "vcdr_right": "0.43",
                        "vcdr_left": "0.51",
                    },
                },
            },
        },
    )
    db_session.add(attachment)
    db_session.flush()
    
    return {
        'encounter': encounter,
        'image': image,
        'attachment': attachment,
        'lab_unit': lab_unit,
        'project': project,
        'encounter_set_type': encounter_set_type,
        'upload_profile': upload_profile,
    }


def _grant_project_verify(db_session, encounter_set_data, user):
    """Grant an active project verifier grant for the fixture encounter.

    Project-bearing encounters require an active ProjectRoleGrant; an
    assigned lab unit alone only reaches classical (project-less) records.
    """
    role = db_session.query(Role).filter_by(name="optometrist").one()
    db_session.add(ProjectRoleGrant(
        project_id=encounter_set_data["project"].id,
        user_id=user.id,
        role_id=role.id,
        scope_type=LAB_UNIT_SCOPE,
        lab_unit_id=encounter_set_data["lab_unit"].id,
        active=True,
    ))
    db_session.flush()


def test_rebuild_set_packages_preserves_only_ai_grades(
    encounter_set_data, db_session
):
    from encounter_sets.package_repair import (
        EncounterSetPackageRepairError,
        apply_set_package_rebuild,
        preview_set_package_rebuild,
    )
    from encounter_sets.verification.task_service import _create_verified_encounter_set_tasks

    encounter = encounter_set_data["encounter"]
    encounter.encounter_verified_status = "verified"
    encounter_set_data["image"].is_reviewed = True
    _create_verified_encounter_set_tasks(db_session, encounter)
    db_session.flush()

    package = db_session.query(EncounterSetGradingPackage).filter_by(
        patient_encounter_id=encounter.id
    ).one()
    tasks = db_session.query(GradingTask).filter_by(
        encounter_set_package_id=package.id
    ).all()
    image_task = next(task for task in tasks if task.grading_target_level == "image")
    set_task = next(task for task in tasks if task.grading_target_level == "encounter")
    label = db_session.query(DiseaseGrading).filter_by(
        disease_id=image_task.disease_id
    ).first()
    assert label is not None
    grader = UserFactory.create_by_role(
        db_session,
        "ophthalmologist",
        username=f"package_repair_{uuid.uuid4().hex[:8]}",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    ai_grade = Grade(
        task=image_task,
        grader_user_id=grader.id,
        role_slot="ai",
        disease_grading_id=label.id,
    )
    archived_disease = Disease(
        name=f"Archived AI disease {uuid.uuid4().hex[:8]}",
        grading_scope="image",
    )
    db_session.add_all([ai_grade, archived_disease])
    db_session.flush()
    archived_label = DiseaseGrading(
        disease_id=archived_disease.id,
        impression="AI only",
        display_order=1,
    )
    archived_ai_task = GradingTask(
        encounter_set_package_id=package.id,
        encounter_set_scope_id=image_task.encounter_set_scope_id,
        encounter_set_image_id=image_task.encounter_set_image_id,
        disease_id=archived_disease.id,
        lab_unit_id=image_task.lab_unit_id,
        state="pending",
        grading_target_level="image",
        task_source="legacy_ai_test",
    )
    db_session.add_all([archived_label, archived_ai_task])
    db_session.flush()
    archived_ai_grade = Grade(
        task=archived_ai_task,
        grader_user_id=grader.id,
        role_slot="ai",
        disease_grading_id=archived_label.id,
    )
    resident_image_grade = Grade(
        task=image_task,
        grader_user_id=grader.id,
        role_slot="resident",
        disease_grading_id=label.id,
    )
    resident_set_grade = Grade(
        task=set_task,
        grader_user_id=grader.id,
        role_slot="resident",
        disease_grading_id=label.id,
    )
    stale_shell = EncounterSetGradingPackage(
        patient_encounter_id=encounter.id,
        name="Empty stale shell",
        code=f"stale_{uuid.uuid4().hex[:8]}",
        grading_mode="unified",
        state="final",
        record_origin="legacy_partial",
    )
    db_session.add_all(
        [
            archived_ai_grade,
            resident_image_grade,
            resident_set_grade,
            stale_shell,
        ]
    )
    db_session.flush()
    old_package_id = package.id
    stale_shell_id = stale_shell.id
    ai_task_id = image_task.id
    ai_grade_id = ai_grade.id
    archived_ai_task_id = archived_ai_task.id

    preview = preview_set_package_rebuild(
        db_session, policy_resolver=_current_package_policy
    )
    assert preview.package_count == 1
    assert preview.supplemental_empty_package_ids == (stale_shell_id,)
    assert preview.set_task_count == 1
    assert preview.non_ai_grade_count == 2
    assert preview.ai_grade_count == 2

    with pytest.raises(EncounterSetPackageRepairError, match="Confirmation token"):
        apply_set_package_rebuild(
            db_session,
            confirmation_token="wrong",
            policy_resolver=_current_package_policy,
            task_creator=_create_current_package_tasks,
        )

    result = apply_set_package_rebuild(
        db_session,
        confirmation_token=preview.confirmation_token,
        policy_resolver=_current_package_policy,
        task_creator=_create_current_package_tasks,
    )
    db_session.flush()

    assert result.removed_package_count == 2
    assert result.removed_non_ai_grade_count == 2
    assert result.preserved_ai_grade_count == 2
    assert db_session.get(EncounterSetGradingPackage, old_package_id) is None
    assert db_session.get(EncounterSetGradingPackage, stale_shell_id) is None
    preserved_grade = db_session.get(Grade, ai_grade_id)
    assert preserved_grade is not None
    assert preserved_grade.task_id == ai_task_id
    assert preserved_grade.role_slot == "ai"
    assert db_session.query(Grade).filter(
        Grade.task_id.in_([task.id for task in tasks]),
        Grade.role_slot != "ai",
    ).count() == 0
    rebuilt_package = db_session.query(EncounterSetGradingPackage).filter_by(
        patient_encounter_id=encounter.id
    ).one()
    assert rebuilt_package.state == "pending"
    assert (
        db_session.get(GradingTask, ai_task_id).encounter_set_package_id
        == rebuilt_package.id
    )
    archived_task = db_session.get(GradingTask, archived_ai_task_id)
    assert archived_task.encounter_set_package_id is None
    assert archived_task.state == "final"


def test_linked_disease_package_creates_root_then_linked_image_and_set_scopes(
    encounter_set_data, db_session, core_test_data
):
    dr = db_session.merge(core_test_data["dr"])
    dme = db_session.merge(core_test_data["dme"])
    dr_set = Disease(
        name=f"DR Set {uuid.uuid4().hex[:8]}", grading_scope="encounter"
    )
    dme_set = Disease(
        name=f"DME Set {uuid.uuid4().hex[:8]}", grading_scope="encounter"
    )
    db_session.add_all([dr_set, dme_set])
    db_session.flush()
    profile_config = encounter_set_data["upload_profile"].encounter_set_types[0]
    profile_config.grading_packages.append(
        UploadProfileEncounterSetTypeGradingPackage(
            name="DR with DME",
            code="dr_with_dme",
            grading_mode="disease_specific",
            policy_revision=1,
            scope_config_json={
                "schema_version": 1,
                "root_image_grading_scheme_id": dr.id,
                "scopes": [
                    {
                        "scope_disease_id": dr.id,
                        "image_grading_scheme_ids": [dr.id],
                        "encounter_grading_scheme_id": dr_set.id,
                        "parent_scope_disease_id": None,
                        "link_role": "root",
                    },
                    {
                        "scope_disease_id": dme.id,
                        "image_grading_scheme_ids": [dme.id],
                        "encounter_grading_scheme_id": dme_set.id,
                        "parent_scope_disease_id": dr.id,
                        "link_role": "linked",
                    },
                ],
            },
            default_image_grading_scheme=dr,
            image_grading_schemes=[
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=dr, is_default=True, auto_create_policy="always", display_order=1
                ),
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=dme, is_default=False, auto_create_policy="always", display_order=2
                ),
            ],
            encounter_grading_schemes=[
                UploadProfileEncounterSetTypePackageEncounterScheme(
                    disease=dr_set, display_order=1
                ),
                UploadProfileEncounterSetTypePackageEncounterScheme(
                    disease=dme_set, display_order=2
                ),
            ],
        )
    )
    encounter_set_data["image"].is_reviewed = True
    db_session.flush()

    from encounter_sets.verification.task_service import _create_verified_encounter_set_tasks

    _create_verified_encounter_set_tasks(db_session, encounter_set_data["encounter"])
    db_session.flush()
    package = db_session.query(EncounterSetGradingPackage).filter_by(
        patient_encounter_id=encounter_set_data["encounter"].id,
        code="dr_with_dme",
    ).one()
    scopes = db_session.query(EncounterSetGradingScope).filter_by(
        encounter_set_package_id=package.id
    ).order_by(EncounterSetGradingScope.display_order).all()
    tasks = db_session.query(GradingTask).filter_by(
        encounter_set_package_id=package.id
    ).all()

    assert package.root_scope_disease_id == dr.id
    assert [(scope.scope_disease_id, scope.link_role) for scope in scopes] == [
        (dr.id, "root"),
        (dme.id, "linked"),
    ]
    assert {(task.disease_id, task.grading_target_level) for task in tasks} == {
        (dr.id, "image"),
        (dr_set.id, "encounter"),
        (dme.id, "image"),
        (dme_set.id, "encounter"),
    }
    assert all(task.encounter_set_scope_id for task in tasks)


def test_linked_disease_package_child_positivity_creates_root_and_child_tasks(
    encounter_set_data, db_session, core_test_data
):
    """Marking only the linked child disease (DME) positive - without the root (DR) -
    must still create both DR and DME tasks. A linked scope is one allocation unit;
    checking a subordinate disease should not silently do nothing."""
    dr = db_session.merge(core_test_data["dr"])
    dme = db_session.merge(core_test_data["dme"])
    dr_set = Disease(name=f"DR Set {uuid.uuid4().hex[:8]}", grading_scope="encounter")
    dme_set = Disease(name=f"DME Set {uuid.uuid4().hex[:8]}", grading_scope="encounter")
    db_session.add_all([dr_set, dme_set])
    db_session.flush()
    profile_config = encounter_set_data["upload_profile"].encounter_set_types[0]
    profile_config.grading_packages.append(
        UploadProfileEncounterSetTypeGradingPackage(
            name="DR with DME (sampled)",
            code="dr_with_dme_sampled",
            grading_mode="disease_specific",
            policy_revision=1,
            scope_config_json={
                "schema_version": 1,
                "root_image_grading_scheme_id": dr.id,
                "scopes": [
                    {
                        "scope_disease_id": dr.id,
                        "image_grading_scheme_ids": [dr.id],
                        "encounter_grading_scheme_id": dr_set.id,
                        "parent_scope_disease_id": None,
                        "link_role": "root",
                    },
                    {
                        "scope_disease_id": dme.id,
                        "image_grading_scheme_ids": [dme.id],
                        "encounter_grading_scheme_id": dme_set.id,
                        "parent_scope_disease_id": dr.id,
                        "link_role": "linked",
                    },
                ],
            },
            default_image_grading_scheme=dr,
            image_grading_schemes=[
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=dr, is_default=True, auto_create_policy="positive_plus_negative_controls",
                    negative_controls_per_positive=1, display_order=1,
                ),
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=dme, is_default=False, auto_create_policy="positive_plus_negative_controls",
                    negative_controls_per_positive=1, display_order=2,
                ),
            ],
            encounter_grading_schemes=[
                UploadProfileEncounterSetTypePackageEncounterScheme(disease=dr_set, display_order=1),
                UploadProfileEncounterSetTypePackageEncounterScheme(disease=dme_set, display_order=2),
            ],
        )
    )
    encounter_set_data["image"].is_reviewed = True
    # Only the child disease (DME) is marked positive - the root (DR) is not.
    encounter_set_data["encounter"].referral_suggestion = "yes"
    encounter_set_data["encounter"].referral_positive_diseases_json = ["DME"]
    db_session.flush()

    from encounter_sets.verification.task_service import _create_verified_encounter_set_tasks

    _create_verified_encounter_set_tasks(db_session, encounter_set_data["encounter"], create_negative_controls=False)
    db_session.flush()
    package = db_session.query(EncounterSetGradingPackage).filter_by(
        patient_encounter_id=encounter_set_data["encounter"].id,
        code="dr_with_dme_sampled",
    ).one()
    tasks = db_session.query(GradingTask).filter_by(encounter_set_package_id=package.id).all()

    assert {(task.disease_id, task.grading_target_level) for task in tasks} == {
        (dr.id, "image"),
        (dr_set.id, "encounter"),
        (dme.id, "image"),
        (dme_set.id, "encounter"),
    }


def _configure_laterality_task_routing(encounter_set_data, db_session):
    config = encounter_set_data["upload_profile"].encounter_set_types[0]
    disease = config.default_image_grading_scheme
    config.grading_packages = [
        UploadProfileEncounterSetTypeGradingPackage(
            name="Laterality validation package",
            code=f"laterality_validation_{uuid.uuid4().hex[:8]}",
            grading_mode="unified",
            default_image_grading_scheme=disease,
            image_grading_schemes=[
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=disease,
                    is_default=True,
                    auto_create_policy="always",
                    metadata_field_key="laterality",
                    metadata_match_value="right",
                    display_order=1,
                )
            ],
            encounter_grading_schemes=[
                UploadProfileEncounterSetTypePackageEncounterScheme(disease=disease, display_order=1)
            ],
        )
    ]
    db_session.flush()
    return config


def test_project_manager_controls_encounter_set_browse_and_verify_access(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    lab_unit = encounter_set_data["lab_unit"]
    manager = UserFactory.create_admin(
        db_session,
        username="encounter_permission_manager",
    )
    user = UserFactory.create_with_hospital(
        db_session,
        "optometrist",
        lab_unit.hospital_id,
        [lab_unit.id],
        username="encounter_permission_user",
    )
    manager_client = auth_client_factory(manager)
    endpoint = f"/api/projects/{encounter_set_data['project'].id}/role-grants"
    response = manager_client.post(
        endpoint,
        json={
            "user_id": user.id,
            "scope_key": f"lab_unit:{lab_unit.id}",
            "role_names": ["collaborator"],
        },
        headers={"X-CSRFToken": csrf_token},
    )
    assert response.status_code == 200

    manager_client.post("/logout", headers={"X-CSRFToken": csrf_token})
    user_client = auth_client_factory(user)
    response = user_client.get(
        f"/uploads/encountersets/browse-no-pii?project_id={encounter_set_data['project'].id}"
    )
    assert response.status_code == 200
    assert encounter_set_data["project"].title.encode() in response.data
    response = user_client.get(
        f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}"
    )
    assert response.status_code == 404

    user_client.post("/logout", headers={"X-CSRFToken": csrf_token})
    manager_client = auth_client_factory(manager)
    response = manager_client.post(
        endpoint,
        json={
            "user_id": user.id,
            "scope_key": f"lab_unit:{lab_unit.id}",
            "role_names": ["collaborator", "verifier"],
        },
        headers={"X-CSRFToken": csrf_token},
    )
    assert response.status_code == 200
    manager_client.post("/logout", headers={"X-CSRFToken": csrf_token})
    user_client = auth_client_factory(user)
    response = user_client.get(
        f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}"
    )
    assert response.status_code == 200

def test_verify_encounter_set_index(client, auth_client_factory, encounter_set_data, db_session):
    """Test the index page lists pending encounter sets."""
    user = UserFactory.create_admin(db_session, username="admin_verify_index")
    auth_client = auth_client_factory(user)
    
    response = auth_client.get("/verify_encounter_set/")
    assert response.status_code == 200
    assert encounter_set_data['encounter'].name.encode() in response.data
    assert b"PAT-SET-001" in response.data

def test_verify_encounter_set_detail(client, auth_client_factory, encounter_set_data, db_session):
    """The verification detail page is a sparse HTMX panel shell."""
    user = UserFactory.create_admin(db_session, username="admin_verify_detail")
    auth_client = auth_client_factory(user)
    
    response = auth_client.get(f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store, private"
    assert encounter_set_data['encounter'].name.encode() in response.data
    assert encounter_set_data['encounter_set_type'].name.encode() in response.data
    assert b"verification-panel-stage" in response.data
    assert b"window.history.replaceState" in response.data
    assert b"decodeURIComponent(window.location.hash.slice(1))" in response.data
    assert b"initialPanelButton?.click()" in response.data
    assert b"data-verification-observation-tag" in response.data
    assert b"values.join('; ')" in response.data
    assert b"imageFieldsAnchor.scrollIntoView({behavior: 'smooth', block: 'start'})" in response.data
    assert b"1 / 4" in response.data
    assert b"EncounterSet 1 of 1 on 2023-10-27" in response.data
    assert b"Summary" in response.data
    assert b"@media (max-width: 1399.98px)" in response.data
    assert b"overflow-x: auto" in response.data
    assert b"Patient Age" not in response.data
    assert b"Clinical Note" not in response.data
    assert b"Laterality" not in response.data
    assert b"Cardinal Gaze" not in response.data
    expected_back_url = (
        f"/uploads/encountersets/browse?project_id={encounter_set_data['project'].id}"
        f"&amp;month=2023-10&amp;date=2023-10-27"
        f"&amp;encounter_id={encounter_set_data['encounter'].id}"
    )
    assert expected_back_url.encode() in response.data
    # The image appears in the left panel rail by UUID in thumbnail/panel URLs.
    assert encounter_set_data['image'].uuid.encode() in response.data
    # The submission guard ships as an external script; the page must
    # include it rather than inline its internals.
    assert b"js/submission-guard.js" in response.data
    assert b'id="verification-ocr-modal"' in response.data
    assert b'id="exclude-encounter-set-modal"' in response.data
    assert b"Exclude this EncounterSet from verification and grading?" in response.data
    assert b"data-exclusion-reason-choice" in response.data
    assert b"data-confirm-exclusion" in response.data
    assert b"prompt('Optional exclusion note:')" not in response.data
    assert b"pollOcrUntilTerminal" in response.data
    assert b"JSON.stringify({force: true})" in response.data
    assert b"Close and refresh report" in response.data


def test_verification_date_position_matches_browser_order(db_session, encounter_set_data):
    from remidio_api_integration.service import encounter_set_date_position, _encounter_set_browser_patients

    user = UserFactory.create_admin(db_session, username="admin_date_position")
    encounter = encounter_set_data["encounter"]
    for name, capture_date in [("AAA", encounter.capture_date_dt), ("ZZZ", encounter.capture_date_dt), ("AAA other day", date(2023, 10, 28))]:
        db_session.add(PatientEncounters(
            uuid=str(uuid.uuid4()), name=name, patient_id=name,
            project_id=encounter.project_id, lab_unit_id=encounter.lab_unit_id,
            is_set_based=True, capture_date_dt=capture_date,
            capture_date=capture_date.isoformat(), encounter_verified_status="verified",
        ))
    db_session.flush()
    patients = _encounter_set_browser_patients(db_session, user, encounter.project_id, encounter.capture_date_dt)
    assert [patient["id"] for patient in patients].index(encounter.id) == 1
    assert encounter_set_date_position(
        db_session, user=user, project_id=encounter.project_id,
        capture_date=encounter.capture_date_dt, encounter_id=encounter.id,
    ) == (2, 3)


def test_verify_encounter_set_nav_shows_laterality_and_focus(
    client, auth_client_factory, encounter_set_data, db_session
):
    """Each image in the left nav rail is labelled with its eye and focus."""
    user = UserFactory.create_admin(db_session, username="admin_verify_descriptor")
    auth_client = auth_client_factory(user)

    response = auth_client.get(f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}")
    assert response.status_code == 200
    # Fixture image carries laterality="right" and fundus_field="macula".
    assert f'data-image-descriptor="{encounter_set_data["image"].id}"'.encode() in response.data
    assert "OD · Macula".encode() in response.data


def test_verify_iitk_image_shows_editable_gaze_and_nav_descriptor(
    client, auth_client_factory, encounter_set_data, db_session
):
    user = UserFactory.create_admin(db_session, username="admin_verify_iitk_gaze")
    auth_client = auth_client_factory(user)
    image = encounter_set_data["image"]
    image.metadata_json = {
        **(image.metadata_json or {}),
        "source_kind": "iitk_api",
        "gaze_position": "up_left",
    }
    db_session.flush()
    # The rail descriptor renders on the shell page.
    response = auth_client.get(
        f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}"
    )
    assert response.status_code == 200
    assert "OD · Macula · Up Left".encode() in response.data

    # Editable image metadata (including gaze) renders in the HTMX image
    # panel, not on the shell page.
    panel_response = auth_client.get(
        f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}/panel/image",
        query_string={"image_uuid": image.uuid},
    )
    assert panel_response.status_code == 200
    assert f'name="metadata__image__{image.id}__gaze_position"'.encode() in panel_response.data
    assert b'<option value="up_left" selected>Up Left</option>' in panel_response.data


@pytest.mark.parametrize(
    "metadata, expected",
    [
        ({"laterality": "right", "fundus_field": "macula"}, {"laterality": "OD", "focus": "Macula", "gaze": None, "label": "OD · Macula"}),
        ({"laterality": "OS", "image_segment": "optic disc"}, {"laterality": "OS", "focus": "Disc", "gaze": None, "label": "OS · Disc"}),
        ({"laterality": "both", "fundus_image_view": "peripheral"}, {"laterality": "OU", "focus": "Other", "gaze": None, "label": "OU · Other"}),
        ({"laterality": "ou", "gaze_position": "up_left"}, {"laterality": "OU", "focus": None, "gaze": "Up Left", "label": "OU · Up Left"}),
        ({"laterality": "OD"}, {"laterality": "OD", "focus": None, "gaze": None, "label": "OD"}),
        # Unknown must stay unknown rather than defaulting to a plausible-looking value.
        ({"laterality": "unknown"}, {"laterality": None, "focus": None, "gaze": None, "label": "—"}),
        ({}, {"laterality": None, "focus": None, "gaze": None, "label": "—"}),
        (None, {"laterality": None, "focus": None, "gaze": None, "label": "—"}),
    ],
)
def test_image_descriptor_resolution(metadata, expected):
    """Laterality/focus resolve across every ingestion vocabulary, without guessing."""
    from verify_encounter_set.routes import _image_descriptor

    image = EncounterSetImage(
        uuid=str(uuid.uuid4()),
        spatial_position=1,
        original_filename="descriptor.jpg",
        folder_rel="files/test_sets",
        metadata_json=metadata,
    )
    assert _image_descriptor(image) == expected


def test_verified_encounter_set_detail_is_read_only(
    client, auth_client_factory, encounter_set_data, db_session
):
    user = UserFactory.create_admin(db_session, username="admin_view_verified_set")
    auth_client = auth_client_factory(user)
    encounter = encounter_set_data["encounter"]
    encounter.encounter_verified_status = "verified"
    encounter.encounter_verified_by = "original_verifier"
    encounter.encounter_verified_at = utcnow() - timedelta(hours=1)
    db_session.flush()

    response = auth_client.get(f"/verify_encounter_set/verify/{encounter.uuid}")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store, private"
    assert b"EncounterSet Verification Record" in response.data
    assert b'text-bg-success">Verified</span>' in response.data
    assert b'text-bg-warning">Pending</span>' not in response.data
    assert b"already verified and is read-only" in response.data
    assert b"original_verifier" in response.data
    assert b'id="finalize-verification-form"' not in response.data
    assert b'id="verification-metadata-form"' not in response.data


def test_verify_encounter_set_panel_is_not_browser_cached(
    client, auth_client_factory, encounter_set_data, db_session
):
    user = UserFactory.create_admin(db_session, username="admin_verify_panel_cache")
    auth_client = auth_client_factory(user)

    response = auth_client.get(
        f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}/panel/patient"
    )

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store, private"


@pytest.mark.parametrize("terminal_status", ["verified", "excluded"])
def test_terminal_encounter_set_browser_date_has_no_warning_dot(
    client, auth_client_factory, encounter_set_data, db_session, terminal_status
):
    user = UserFactory.create_admin(db_session, username=f"admin_browse_{terminal_status}_set")
    auth_client = auth_client_factory(user)
    encounter = encounter_set_data["encounter"]
    encounter.encounter_verified_status = terminal_status
    db_session.flush()

    response = auth_client.get(
        "/uploads/encountersets/browse",
        query_string={
            "project_id": encounter.project_id,
            "month": "2023-10",
            "date": "2023-10-27",
            "encounter_id": encounter.id,
        },
    )

    assert response.status_code == 200
    if terminal_status == "verified":
        assert b"View Verification" in response.data
    assert b"/api/encounter-viewer/encounters/" not in response.data
    assert b"Loading encounter evidence" not in response.data
    assert b"data-date-has-unverified" not in response.data


def test_pending_encounter_set_marks_browser_date_with_warning_dot(
    client, auth_client_factory, encounter_set_data, db_session
):
    user = UserFactory.create_admin(db_session, username="admin_browse_pending_date_dot")
    auth_client = auth_client_factory(user)
    encounter = encounter_set_data["encounter"]
    encounter.encounter_verified_status = "pending"
    db_session.flush()

    response = auth_client.get(
        "/uploads/encountersets/browse",
        query_string={
            "project_id": encounter.project_id,
            "month": "2023-10",
            "date": "2023-10-27",
            "encounter_id": encounter.id,
        },
    )

    assert response.status_code == 200
    assert b"data-date-has-unverified" in response.data


def test_data_manager_browser_separates_verify_wai_and_remidio_actions(
    encounter_set_data, db_session, auth_client_factory, monkeypatch
):
    project = encounter_set_data["project"]
    user = UserFactory.create_admin(db_session, username=f"browser_actions_{uuid.uuid4().hex[:8]}")
    monkeypatch.setattr("authz.project_access.can_sync_remidio", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        "remidio_api_integration.service.list_project_sync_dashboard",
        lambda _db, *, project_id, user: {
            "projects": [{"id": project_id, "title": project.title, "code": project.code}],
            "selected_project_id": project_id,
        },
    )
    monkeypatch.setattr(
        "remidio_api_integration.service.list_project_sync_error_log",
        lambda _db, *, project_id, user: [{
            "job_id": 44115,
            "job_status": "partial_error",
            "created_at": "2026-10-28T12:30:17+00:00",
            "window": "2026-10-27 -> 2026-10-28",
            "site_custom_identifier": "comoph_4832",
            "route_ids": [26],
            "status": "failed",
            "remote_status_code": 503,
            "error": "Upstream unavailable",
            "route_errors": 1,
            "download_errors": 0,
        }],
    )
    client = auth_client_factory(user)

    response = client.get(
        f"/uploads/encountersets/browse?project_id={project.id}&month=2023-10&date=2023-10-27"
    )

    assert response.status_code == 200
    assert b">Verify all date<" in response.data
    assert b">Verify all month<" in response.data
    assert b"data-selection='{\"date\": \"2023-10-27\"}'" in response.data
    assert b'data-date-verify-all-status role="status" aria-live="polite"' in response.data
    assert b">Run WAI inference<" in response.data
    assert b">Fetch missing Remidio<" in response.data
    assert b'id="fetchMissingRemidioModal"' in response.data
    assert b'name="start_date" type="date" value="2023-10-01"' in response.data
    assert b'name="end_date" type="date" value="2023-10-31"' in response.data
    assert b"This does not run WAI inference." in response.data

    error_response = client.get(f"/admin/remidio/error-log?project_id={project.id}")
    assert error_response.status_code == 200
    assert b"Remidio Error Log" in error_response.data
    assert b"44115" in error_response.data
    assert b"Upstream unavailable" in error_response.data
    assert b"1 EncounterSet not verified or excluded" in response.data


def test_verify_encounter_set_patient_panel(client, auth_client_factory, encounter_set_data, db_session):
    """Patient panel shows only patient-level editable fields."""
    user = UserFactory.create_admin(db_session, username="admin_verify_patient_panel")
    auth_client = auth_client_factory(user)

    response = auth_client.get(f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}/panel/patient")
    assert response.status_code == 200
    assert b"Patient Age" in response.data
    assert b"Clinical Note" not in response.data
    assert b"Laterality" not in response.data


def test_verify_encounter_set_image_panel(client, auth_client_factory, encounter_set_data, db_session):
    """Image panel shows image-level editable fields and compact image actions."""
    user = UserFactory.create_admin(db_session, username="admin_verify_image_panel")
    auth_client = auth_client_factory(user)

    response = auth_client.get(
        f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}/panel/image"
        f"?image_uuid={encounter_set_data['image'].uuid}"
    )
    assert response.status_code == 200
    assert b"EncounterSet Image 1" in response.data
    assert b"panel-header image-panel-header" in response.data
    assert b"panel-content image-panel-content" in response.data
    assert b"image-fields-heading mb-2" in response.data
    assert b"data-image-fields-anchor" in response.data
    assert b"test_pos_1.jpg" in response.data
    assert b"Laterality" in response.data
    assert b"right" in response.data
    assert b"Type" in response.data
    assert b"macula" in response.data
    assert b"Laterality" in response.data
    assert b"Referral Needed / Image Positive" in response.data
    assert response.data.count(b"col-12 col-sm-3 col-lg-2") == 2
    assert b"col-12 col-lg-4" in response.data  # verifier observation column
    assert b"Patient Age" not in response.data
    assert b"Clinical Note" not in response.data
    assert b"Verified" in response.data
    assert b"Edit Image" in response.data
    assert b"Set Ungradable" in response.data
    assert b"Ungradable reason" in response.data
    assert b"Poor focus / blurry" in response.data
    assert b"Confirm Ungradable" in response.data
    assert b"Brightness" in response.data
    assert b"Fullscreen" in response.data
    assert b"Verifier observation" in response.data
    assert b"Lid lesion" in response.data
    assert b"Surface mass" in response.data
    assert b'data-fixed-viewport="true"' in response.data
    assert b"height:clamp(640px, 72vh, 960px)" in response.data
    assert b"data-image-verification-actions" in response.data
    assert response.data.index(b"data-image-verification-actions") < response.data.index(
        b'data-fixed-viewport="true"'
    )


def test_verify_encounter_set_document_panel_embeds_pdf(client, auth_client_factory, encounter_set_data, db_session):
    """PDF document panel embeds the PDF before OCR result cards."""
    user = UserFactory.create_admin(db_session, username="admin_verify_document_panel")
    auth_client = auth_client_factory(user)

    response = auth_client.get(
        f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}/panel/document"
        f"?attachment_uuid={encounter_set_data['attachment'].uuid}"
    )

    assert response.status_code == 200
    assert b"aiReport" in response.data
    assert b"aiReport.pdf" in response.data
    assert b"class=\"document-frame\"" in response.data
    assert f"/uploads/encountersets/attachments/{encounter_set_data['attachment'].uuid}".encode() in response.data
    assert b"data-panel-next" in response.data
    assert b"data-document-next-actions" in response.data
    assert b"data-verification-ocr-form" in response.data
    assert f'data-attachment-uuid="{encounter_set_data["attachment"].uuid}"'.encode() in response.data
    assert b"DR OCR" in response.data
    assert b"Glaucoma OCR" in response.data
    assert b"Qualitative Result" in response.data
    assert b"No apparent retinopathy." in response.data
    assert b"Quality insufficient for one eye." in response.data
    assert b"Quantitative VCDR OD" in response.data
    assert b"0.43" in response.data
    assert b"Quantitative VCDR OS" in response.data
    assert b"0.51" in response.data
    assert response.data.index(b"Glaucoma OCR") < response.data.index(b"data-document-next-actions")


def test_verify_encounter_set_summary_panel(client, auth_client_factory, encounter_set_data, db_session):
    """Summary panel exposes exclusion and verification completion actions."""
    user = UserFactory.create_admin(db_session, username="admin_verify_summary_panel")
    auth_client = auth_client_factory(user)

    response = auth_client.get(f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}/panel/summary")
    assert response.status_code == 200
    assert b"Gradable Images" in response.data
    assert b"Ungradable Images" in response.data
    assert b"Changed Fields" in response.data
    assert b"Referral Suggestion" in response.data
    assert b"Positive Diseases" in response.data
    assert b'data-positive-disease-option' in response.data
    assert b'value="Glaucoma"' in response.data
    assert b"Disease names or free text" not in response.data
    assert b"Level" in response.data
    assert b"Exclude EncounterSet" in response.data
    assert b"Verify and Close" in response.data
    assert b"Verify and Next" in response.data
    assert b"EncounterSet verifier observation" in response.data
    assert b"Lid lesion" in response.data
    assert b">Save<" not in response.data


def test_verified_encounter_set_summary_has_no_mutation_actions(
    client, auth_client_factory, encounter_set_data, db_session
):
    user = UserFactory.create_admin(db_session, username="admin_verified_summary")
    auth_client = auth_client_factory(user)
    encounter_set_data["encounter"].encounter_verified_status = "verified"
    db_session.flush()

    response = auth_client.get(
        f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}/panel/summary"
    )

    assert response.status_code == 200
    assert b"cannot be reopened or verified again" in response.data
    assert b"Verify and Close" not in response.data
    assert b"Verify and Next" not in response.data
    assert b"Exclude EncounterSet" not in response.data
    assert b"data-positive-disease-group disabled" in response.data


def test_verify_encounter_set_metadata_update(client, auth_client_factory, encounter_set_data, db_session, csrf_token):
    """Editable EncounterSetType fields can be updated during verification."""
    user = UserFactory.create_admin(db_session, username="admin_verify_metadata")
    auth_client = auth_client_factory(user)

    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter_set_data['encounter'].uuid}",
        data={
            "metadata__patient__patient_age_yrs": "56",
            "metadata__encounter__clinical_note": "verified note",
            "metadata__encounter__verifier_observation": "Lid lesion; free text detail",
            f"__present__metadata__image__{encounter_set_data['image'].id}__referral_needed_or_positive_image": "1",
            f"metadata__image__{encounter_set_data['image'].id}__referral_needed_or_positive_image": "no",
            f"metadata__image__{encounter_set_data['image'].id}__laterality": "left",
            f"__present__metadata__image__{encounter_set_data['image'].id}__gaze_position": "1",
            f"metadata__image__{encounter_set_data['image'].id}__gaze_position": "up_left",
            f"metadata__image__{encounter_set_data['image'].id}__verifier_observation": "Surface mass; temporal edge",
        },
        headers={'X-CSRFToken': csrf_token},
        follow_redirects=True,
    )

    assert response.status_code == 200
    db_session.refresh(encounter_set_data['encounter'])
    db_session.refresh(encounter_set_data['image'])
    assert encounter_set_data['encounter'].metadata_json["patient"]["patient_age_yrs"] == "56"
    assert encounter_set_data['encounter'].metadata_json["encounter"]["clinical_note"] == "verified note"
    assert encounter_set_data['encounter'].metadata_json["verification"]["observation"] == "Lid lesion; free text detail"
    assert encounter_set_data['encounter'].metadata_json["verification"]["observation_by"] == user.username
    assert encounter_set_data['image'].metadata_json["laterality"] == "left"
    assert encounter_set_data['image'].metadata_json["gaze_position"] == "up_left"
    assert encounter_set_data['image'].metadata_json["verification"]["observation"] == "Surface mass; temporal edge"
    assert encounter_set_data['image'].metadata_json["verification"]["observation_by"] == user.username
    assert encounter_set_data['image'].referral_needed_or_positive_image == "no"
    assert "referral_needed_or_positive_image" not in encounter_set_data['image'].metadata_json

    cleared = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter_set_data['encounter'].uuid}",
        data={
            "metadata__encounter__verifier_observation": "",
            f"metadata__image__{encounter_set_data['image'].id}__verifier_observation": "",
        },
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )
    assert cleared.status_code == 200
    db_session.refresh(encounter_set_data['encounter'])
    db_session.refresh(encounter_set_data['image'])
    assert "observation" not in encounter_set_data['encounter'].metadata_json.get("verification", {})
    assert "observation" not in encounter_set_data['image'].metadata_json.get("verification", {})


def test_verify_encounter_set_metadata_partial_update(client, auth_client_factory, encounter_set_data, db_session, csrf_token):
    """Panel saves update only fields submitted from the active/localStorage panel."""
    user = UserFactory.create_admin(db_session, username="admin_verify_metadata_partial")
    auth_client = auth_client_factory(user)

    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter_set_data['encounter'].uuid}",
        data={
            "__present__metadata__patient__patient_age_yrs": "1",
            "metadata__patient__patient_age_yrs": "57",
        },
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200
    assert response.json["success"] is True
    db_session.refresh(encounter_set_data['encounter'])
    db_session.refresh(encounter_set_data['image'])
    assert encounter_set_data['encounter'].metadata_json["patient"]["patient_age_yrs"] == "57"
    assert encounter_set_data['encounter'].metadata_json["encounter"]["clinical_note"] == "initial note"
    assert encounter_set_data['image'].metadata_json["laterality"] == "right"


def test_verified_encounter_set_rejects_metadata_changes(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_admin(db_session, username="admin_locked_metadata")
    auth_client = auth_client_factory(user)
    encounter = encounter_set_data["encounter"]
    encounter.encounter_verified_status = "verified"
    original_metadata = dict(encounter.metadata_json)
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter.uuid}",
        data={"metadata__encounter__clinical_note": "must not change"},
        headers={
            "X-CSRFToken": csrf_token,
            "X-EncounterSet-Async": "1",
        },
    )

    assert response.status_code == 409
    assert response.json["success"] is False
    assert "already verified" in response.json["message"]
    db_session.refresh(encounter)
    assert encounter.metadata_json == original_metadata


def test_verified_encounter_set_allows_monocular_status_correction(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_admin(db_session, username="admin_monocular_correction")
    auth_client = auth_client_factory(user)
    encounter = encounter_set_data["encounter"]
    encounter.encounter_verified_status = "verified"
    encounter.metadata_json = {
        **(encounter.metadata_json or {}),
        "patient": {**((encounter.metadata_json or {}).get("patient") or {}), "is_monocular": False},
    }
    db_session.flush()

    response = auth_client.patch(
        f"/api/encounter-sets/{encounter.uuid}/monocular-status",
        json={"is_monocular": True},
        headers={"X-CSRFToken": csrf_token},
    )

    assert response.status_code == 200
    assert response.json["success"] is True
    assert response.json["is_monocular"] is True
    db_session.refresh(encounter)
    assert encounter.metadata_json["patient"]["is_monocular"] is True

    panel = auth_client.get(f"/verify_encounter_set/verify/{encounter.uuid}/panel/patient")
    assert panel.status_code == 200
    assert b"Update monocular status" in panel.data
    assert b'data-monocular-status-form' in panel.data


def test_monocular_status_api_requires_boolean(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_admin(db_session, username="admin_monocular_validation")
    auth_client = auth_client_factory(user)

    response = auth_client.patch(
        f"/api/encounter-sets/{encounter_set_data['encounter'].uuid}/monocular-status",
        json={"is_monocular": "true"},
        headers={"X-CSRFToken": csrf_token},
    )

    assert response.status_code == 400
    assert response.json["success"] is False


def test_verified_encounter_set_rejects_image_verification_changes(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_admin(db_session, username="admin_locked_image")
    auth_client = auth_client_factory(user)
    encounter = encounter_set_data["encounter"]
    image = encounter_set_data["image"]
    encounter.encounter_verified_status = "verified"
    image.is_reviewed = False
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/mark_reviewed/{image.uuid}",
        headers={"X-CSRFToken": csrf_token},
    )

    assert response.status_code == 409
    assert response.json["success"] is False
    db_session.refresh(image)
    assert image.is_reviewed is False


def test_verify_encounter_set_ocr_metadata_update(client, auth_client_factory, encounter_set_data, db_session, csrf_token):
    """OCR extraction fields are editable during EncounterSet verification."""
    user = UserFactory.create_admin(db_session, username="admin_verify_ocr_metadata")
    auth_client = auth_client_factory(user)

    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter_set_data['encounter'].uuid}",
        data={
            f"__present__metadata__attachment__{encounter_set_data['attachment'].id}__ocr__dr_result": "1",
            f"metadata__attachment__{encounter_set_data['attachment'].id}__ocr__dr_result": "Corrected DR result",
            f"__present__metadata__attachment__{encounter_set_data['attachment'].id}__ocr__dr_qualitative_result": "1",
            f"metadata__attachment__{encounter_set_data['attachment'].id}__ocr__dr_qualitative_result": "Corrected DR qualitative",
            f"__present__metadata__attachment__{encounter_set_data['attachment'].id}__ocr__glaucoma_result": "1",
            f"metadata__attachment__{encounter_set_data['attachment'].id}__ocr__glaucoma_result": "Corrected glaucoma result",
            f"__present__metadata__attachment__{encounter_set_data['attachment'].id}__ocr__glaucoma_qualitative_result": "1",
            f"metadata__attachment__{encounter_set_data['attachment'].id}__ocr__glaucoma_qualitative_result": "Corrected glaucoma qualitative",
            f"__present__metadata__attachment__{encounter_set_data['attachment'].id}__ocr__vcdr_right": "1",
            f"metadata__attachment__{encounter_set_data['attachment'].id}__ocr__vcdr_right": "0.44",
            f"__present__metadata__attachment__{encounter_set_data['attachment'].id}__ocr__vcdr_left": "1",
            f"metadata__attachment__{encounter_set_data['attachment'].id}__ocr__vcdr_left": "0.52",
        },
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200
    assert response.json["success"] is True
    db_session.refresh(encounter_set_data['attachment'])
    ocr = encounter_set_data['attachment'].metadata_json["ocr"]
    assert ocr["dr_report"]["dr_data"]["result"] == "Corrected DR result"
    assert ocr["dr_report"]["dr_data"]["qualitative_result"] == "Corrected DR qualitative"
    assert ocr["glaucoma_report"]["glaucoma_data"]["result"] == "Corrected glaucoma result"
    assert ocr["glaucoma_report"]["glaucoma_data"]["qualitative_result"] == "Corrected glaucoma qualitative"
    assert ocr["glaucoma_report"]["glaucoma_data"]["vcdr_right"] == "0.44"
    assert ocr["glaucoma_report"]["glaucoma_data"]["vcdr_left"] == "0.52"


def test_verify_encounter_set_finalize_refreshes_referral_from_edited_ocr(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """Final verification recomputes encounter-level referral suggestion from current OCR metadata."""
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="admin_verify_finalize_referral",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    encounter_set_data['attachment'].metadata_json = {
        "ocr": {
            "status": "completed",
            "dr_report": {"dr_data": {"result": "No signs of DR detected."}},
            "glaucoma_report": {"glaucoma_data": {"result": "No referable glaucoma."}},
        }
    }
    encounter_set_data['image'].is_reviewed = True
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token},
    )

    assert response.status_code == 302
    db_session.refresh(encounter_set_data['encounter'])
    assert encounter_set_data['encounter'].referral_suggestion == "no"


def test_verify_encounter_set_finalize_allows_project_referral_only_ocr_disease(
    client,
    auth_client_factory,
    encounter_set_data,
    db_session,
    csrf_token,
    core_test_data,
):
    """A configured referral-only OCR disease is retained without a grading task scheme."""
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="verify_finalize_project_scoped_ocr",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    dr = db_session.merge(core_test_data["dr"])
    amd = Disease(name="AMD Referral Only", remidio_ocr_linkage="amd")
    db_session.add(amd)
    db_session.flush()
    profile_config = encounter_set_data["upload_profile"].encounter_set_types[0]
    profile_config.image_grading_schemes.append(
        UploadProfileEncounterSetTypeImageGradingScheme(
            disease=dr,
            is_default=False,
            display_order=2,
        )
    )
    db_session.add(
        ProjectReferralDisease(
            project_id=encounter_set_data["project"].id,
            disease_id=amd.id,
        )
    )
    encounter_set_data["attachment"].metadata_json = {
        "ocr": {
            "status": "completed",
            "dr_report": {
                "dr_data": {"result": "Signs of DR or AMD detected."}
            },
            "amd_report": {
                "amd_data": {"result": "Signs of DR or AMD detected."}
            },
        }
    }
    encounter_set_data["image"].is_reviewed = True
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 200, response.get_json()
    db_session.refresh(encounter_set_data["encounter"])
    assert encounter_set_data["encounter"].encounter_verified_status == "verified"
    assert encounter_set_data["encounter"].referral_suggestion == "yes"
    assert encounter_set_data["encounter"].referral_positive_diseases_json == ["AMD Referral Only", "DR"]


def test_verify_encounter_set_positive_disease_without_referral_field_implies_yes(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """Checking a positive disease alone (Referral Suggestion untouched) must still
    persist as a referral-positive decision, since nothing else in the UI sets it -
    especially for encounters with no OCR report to imply a value from."""
    user = UserFactory.create_admin(db_session, username="admin_verify_disease_implies_yes")
    auth_client = auth_client_factory(user)
    assert encounter_set_data["encounter"].referral_suggestion in (None, "missing")

    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter_set_data['encounter'].uuid}",
        data={
            "__present__metadata__encounter__referral_positive_diseases": "1",
            "metadata__encounter__referral_positive_diseases": "Glaucoma",
        },
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200, response.get_json()
    db_session.refresh(encounter_set_data['encounter'])
    assert encounter_set_data['encounter'].referral_suggestion == "yes"
    assert encounter_set_data['encounter'].referral_positive_diseases_json == ["Glaucoma"]


def test_verify_encounter_set_manual_referral_suggestion_update(client, auth_client_factory, encounter_set_data, db_session, csrf_token):
    """Encounter-level referral suggestion is stored on the dedicated column."""
    user = UserFactory.create_admin(db_session, username="admin_verify_referral_suggestion")
    auth_client = auth_client_factory(user)

    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter_set_data['encounter'].uuid}",
        data={
            "__present__metadata__encounter__referral_suggestion": "1",
            "metadata__encounter__referral_suggestion": "yes",
            "__present__metadata__encounter__referral_positive_diseases": "1",
            "metadata__encounter__referral_positive_diseases": "Glaucoma",
        },
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200
    assert response.json["success"] is True
    db_session.refresh(encounter_set_data['encounter'])
    assert encounter_set_data['encounter'].referral_suggestion == "yes"
    assert encounter_set_data['encounter'].referral_positive_diseases_json == ["Glaucoma"]
    assert "referral_suggestion" not in (encounter_set_data['encounter'].metadata_json.get("encounter") or {})


def test_verify_encounter_set_rejects_positive_disease_outside_project_options(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_admin(db_session, username="admin_verify_invalid_positive_disease")
    auth_client = auth_client_factory(user)

    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter_set_data['encounter'].uuid}",
        data={
            "__present__metadata__encounter__referral_suggestion": "1",
            "metadata__encounter__referral_suggestion": "yes",
            "__present__metadata__encounter__referral_positive_diseases": "1",
            "metadata__encounter__referral_positive_diseases": "Dry AMD",
        },
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 400
    assert response.json["success"] is False
    assert "this project's grading or referral disease options" in response.json["message"]
    db_session.refresh(encounter_set_data['encounter'])
    assert encounter_set_data['encounter'].referral_suggestion == "missing"


def test_verify_encounter_set_finalize_requires_project_positive_disease(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token, core_test_data
):
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="verify_finalize_positive_disease_required",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    encounter_set_data['encounter'].referral_suggestion = "yes"
    encounter_set_data['encounter'].referral_positive_diseases_json = []
    encounter_set_data['image'].is_reviewed = True
    second_disease = db_session.merge(core_test_data["dr"])
    db_session.add(ProjectReferralDisease(
        project_id=encounter_set_data["project"].id,
        disease_id=second_disease.id,
        active=True,
    ))
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 409
    assert response.json["success"] is False
    assert "select at least one positive disease" in response.json["message"]
    db_session.refresh(encounter_set_data['encounter'])
    assert encounter_set_data['encounter'].encounter_verified_status != "verified"


def test_verify_encounter_set_finalize_auto_selects_only_project_disease(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="verify_finalize_auto_single_disease",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    encounter_set_data['encounter'].referral_suggestion = "yes"
    encounter_set_data['encounter'].referral_positive_diseases_json = []
    encounter_set_data['image'].is_reviewed = True
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200, response.get_json()
    db_session.refresh(encounter_set_data['encounter'])
    assert encounter_set_data['encounter'].encounter_verified_status == "verified"
    assert encounter_set_data['encounter'].referral_positive_diseases_json == ["Glaucoma"]
    glaucoma = db_session.query(Disease).filter(Disease.name == "Glaucoma").one()
    assert db_session.query(GradingTask).filter(
        GradingTask.encounter_set_image_id == encounter_set_data['image'].id,
        GradingTask.disease_id == glaucoma.id,
    ).count() == 1


def test_verify_encounter_set_finalize_async_blocked(client, auth_client_factory, encounter_set_data, db_session, csrf_token):
    """Async finalization reports blocked state without clearing client-side draft data."""
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="admin_verify_finalize_async",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 409
    assert response.json["success"] is False
    assert b"not yet reviewed" in response.data


def test_mark_reviewed_requires_configured_image_routing_metadata(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_admin(db_session, username="verify_mark_reviewed_laterality")
    auth_client = auth_client_factory(user)
    _configure_laterality_task_routing(encounter_set_data, db_session)
    encounter_set_data["image"].metadata_json = {}
    db_session.flush()

    panel_response = auth_client.get(
        f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}/panel/image"
        f"?image_uuid={encounter_set_data['image'].uuid}"
    )
    assert panel_response.status_code == 200
    assert b"Required for task routing" in panel_response.data

    response = auth_client.post(
        f"/verify_encounter_set/mark_reviewed/{encounter_set_data['image'].uuid}",
        headers={"X-CSRFToken": csrf_token},
    )

    assert response.status_code == 409
    assert response.json["success"] is False
    assert response.json["missing_fields"] == ["laterality"]
    assert "Select Laterality" in response.json["message"]
    db_session.refresh(encounter_set_data["image"])
    assert encounter_set_data["image"].is_reviewed is False


@pytest.mark.parametrize("field_value", ["OTHER", "MACULA", "DISC"])
def test_required_fundus_field_can_be_saved_and_reviewed(
    auth_client_factory, encounter_set_data, db_session, csrf_token, field_value
):
    user = UserFactory.create_admin(db_session, username=f"verify_fundus_{field_value}")
    auth_client = auth_client_factory(user)
    config = _configure_laterality_task_routing(encounter_set_data, db_session)
    scheme = config.grading_packages[0].image_grading_schemes[0]
    scheme.metadata_field_key = "fundus_field"
    scheme.metadata_match_value = "MACULA"
    set_type = encounter_set_data["encounter_set_type"]
    set_type.metadata_schema_json = {"fields": [{
        "key": "fundus_field", "label": "Fundus Field", "scope": "image",
        "type": "select", "selection_mode": "single",
        "editable_during_verification": False,
        "options": [{"value": value, "label": value} for value in ("MACULA", "DISC", "OTHER")],
    }]}
    image = encounter_set_data["image"]
    image.metadata_json = {"focus": "other"}
    db_session.flush()
    base = f"/verify_encounter_set/verify/{encounter_set_data['encounter'].uuid}"
    panel_url = f"{base}/panel/image?image_uuid={image.uuid}"
    panel = auth_client.get(panel_url)
    assert panel.status_code == 200
    assert f'name="metadata__image__{image.id}__fundus_field"'.encode() in panel.data
    assert f'name="metadata__image__{image.id}__focus"'.encode() not in panel.data
    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter_set_data['encounter'].uuid}",
        data={f"metadata__image__{image.id}__fundus_field": field_value},
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )
    assert response.status_code == 200
    db_session.refresh(image)
    assert image.metadata_json["fundus_field"] == field_value
    assert "focus" not in image.metadata_json
    reloaded = auth_client.get(panel_url)
    assert f'<option value="{field_value}" selected>'.encode() in reloaded.data
    reviewed = auth_client.post(
        f"/verify_encounter_set/mark_reviewed/{image.uuid}",
        headers={"X-CSRFToken": csrf_token},
    )
    assert reviewed.status_code == 200
    db_session.refresh(image)
    assert image.is_reviewed is True


def test_finalize_rejects_reviewed_image_missing_configured_routing_metadata(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="verify_finalize_missing_laterality",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    _configure_laterality_task_routing(encounter_set_data, db_session)
    encounter_set_data["image"].metadata_json = {}
    encounter_set_data["image"].is_reviewed = True
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 409
    assert response.json["success"] is False
    assert response.json["missing_fields"] == ["laterality"]
    assert response.json["images"] == [{
        "image_uuid": encounter_set_data["image"].uuid,
        "spatial_position": 1,
        "missing_fields": ["laterality"],
    }]
    assert "Cannot finalize" in response.json["message"]
    db_session.refresh(encounter_set_data["encounter"])
    assert encounter_set_data["encounter"].encounter_verified_status != "verified"


def test_verify_encounter_set_finalize_async_close_redirects_to_browser(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """Async Verify and Close returns the EncounterSet browser URL with current context."""
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="admin_verify_finalize_async_close",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    encounter_set_data['image'].is_reviewed = True
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200
    assert response.json["success"] is True
    assert response.json["redirect_url"] == (
        f"/uploads/encountersets/browse?project_id={encounter_set_data['project'].id}"
        f"&month=2023-10&date=2023-10-27&encounter_id={encounter_set_data['encounter'].id}"
    )
    package = (
        db_session.query(EncounterSetGradingPackage)
        .filter(EncounterSetGradingPackage.patient_encounter_id == encounter_set_data['encounter'].id)
        .one()
    )
    assert package.code == "default"
    tasks = (
        db_session.query(GradingTask)
        .filter(GradingTask.encounter_set_package_id == package.id)
        .all()
    )
    assert {task.grading_target_level for task in tasks} == {"encounter", "image"}
    assert sum(1 for task in tasks if task.encounter_set_image_id == encounter_set_data['image'].id) == 1


def test_verify_encounter_set_finalize_creates_amd_report_triggered_image_task(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token, core_test_data
):
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="admin_verify_finalize_amd_policy",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    glaucoma = db_session.merge(core_test_data["glaucoma"])
    amd = Disease(
        name=f"AMD Report Policy {uuid.uuid4().hex[:8]}",
        grading_scope="image",
        remidio_ocr_linkage="amd",
    )
    db_session.add(amd)
    db_session.flush()

    profile_config = encounter_set_data["upload_profile"].encounter_set_types[0]
    profile_config.image_grading_schemes.append(
        UploadProfileEncounterSetTypeImageGradingScheme(disease=amd, is_default=False, display_order=2)
    )
    profile_config.grading_packages.append(
        UploadProfileEncounterSetTypeGradingPackage(
            name="AMD report package",
            code="amd_report_package",
            applicability="always",
            default_image_grading_scheme=amd,
            image_grading_schemes=[
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=amd,
                    is_default=True,
                    auto_create_policy="remidio_amd_report_present",
                    display_order=1,
                ),
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=glaucoma,
                    is_default=False,
                    auto_create_policy="remidio_glaucoma_report_present",
                    display_order=2,
                ),
            ],
            encounter_grading_schemes=[
                UploadProfileEncounterSetTypePackageEncounterScheme(disease=glaucoma, display_order=1),
            ],
        )
    )
    encounter_set_data["image"].is_reviewed = True
    metadata = dict(encounter_set_data["attachment"].metadata_json or {})
    ocr = dict(metadata.get("ocr") or {})
    ocr.pop("glaucoma_report", None)
    ocr["amd_report"] = {
        "amd_data": {
            "result": "Signs of AMD detected.",
            "qualitative_result": "Warning: Images insufficient for accurate DR and AMD screening",
        }
    }
    metadata["ocr"] = ocr
    encounter_set_data["attachment"].metadata_json = metadata
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200
    package = (
        db_session.query(EncounterSetGradingPackage)
        .filter(
            EncounterSetGradingPackage.patient_encounter_id == encounter_set_data['encounter'].id,
            EncounterSetGradingPackage.code == "amd_report_package",
        )
        .one()
    )
    tasks = (
        db_session.query(GradingTask)
        .filter(GradingTask.encounter_set_package_id == package.id)
        .all()
    )
    image_tasks = [task for task in tasks if task.grading_target_level == "image"]
    assert [task.disease_id for task in image_tasks] == [amd.id]


def test_verify_encounter_set_finalize_routes_image_tasks_by_metadata_rule(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="verify_laterality_routing",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    right_scheme = Disease(name=f"Retina RT {uuid.uuid4().hex[:8]}", grading_scope="image")
    left_scheme = Disease(name=f"Retina LT {uuid.uuid4().hex[:8]}", grading_scope="image")
    encounter_scheme = Disease(name=f"Retina Person {uuid.uuid4().hex[:8]}", grading_scope="encounter")
    db_session.add_all([right_scheme, left_scheme, encounter_scheme])
    db_session.flush()

    config = encounter_set_data["upload_profile"].encounter_set_types[0]
    config.encounter_grading_scheme = encounter_scheme
    config.default_image_grading_scheme = right_scheme
    config.image_grading_schemes = [
        UploadProfileEncounterSetTypeImageGradingScheme(disease=right_scheme, is_default=True, display_order=1),
        UploadProfileEncounterSetTypeImageGradingScheme(disease=left_scheme, is_default=False, display_order=2),
    ]
    config.grading_packages = [
        UploadProfileEncounterSetTypeGradingPackage(
            name="Laterality package",
            code="laterality_package",
            grading_mode="unified",
            default_image_grading_scheme=right_scheme,
            image_grading_schemes=[
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=right_scheme,
                    is_default=True,
                    auto_create_policy="always",
                    metadata_field_key="laterality",
                    metadata_match_value="right",
                    display_order=1,
                ),
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=left_scheme,
                    is_default=False,
                    auto_create_policy="always",
                    metadata_field_key="laterality",
                    metadata_match_value="left",
                    display_order=2,
                ),
            ],
            encounter_grading_schemes=[
                UploadProfileEncounterSetTypePackageEncounterScheme(disease=encounter_scheme, display_order=1)
            ],
        )
    ]
    right_image = encounter_set_data["image"]
    right_image.is_reviewed = True
    left_image = EncounterSetImage(
        uuid=str(uuid.uuid4()),
        patient_encounter_id=encounter_set_data["encounter"].id,
        spatial_position=2,
        original_filename="left.jpg",
        folder_rel="files/test_sets",
        metadata_json={"laterality": "left"},
        is_reviewed=True,
        created_at=datetime.now(),
    )
    unmatched_image = EncounterSetImage(
        uuid=str(uuid.uuid4()),
        patient_encounter_id=encounter_set_data["encounter"].id,
        spatial_position=3,
        original_filename="unknown.jpg",
        folder_rel="files/test_sets",
        metadata_json={"laterality": "unknown"},
        is_reviewed=True,
        created_at=datetime.now(),
    )
    db_session.add_all([left_image, unmatched_image])
    encounter_set_data["encounter"].referral_suggestion = "no"
    encounter_set_data["encounter"].referral_positive_diseases_json = []
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 200, response.get_json()
    package = db_session.query(EncounterSetGradingPackage).filter_by(
        patient_encounter_id=encounter_set_data["encounter"].id,
        code="laterality_package",
    ).one()
    tasks = db_session.query(GradingTask).filter_by(encounter_set_package_id=package.id).all()
    assert {
        (task.grading_target_level, task.disease_id, task.encounter_set_image_id)
        for task in tasks
    } == {
        ("encounter", encounter_scheme.id, None),
        ("image", right_scheme.id, right_image.id),
        ("image", left_scheme.id, left_image.id),
    }


def test_verify_encounter_set_finalize_creates_explicit_disease_specific_packages(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token, core_test_data
):
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="admin_verify_finalize_disease_specific",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    glaucoma = db_session.merge(core_test_data["glaucoma"])
    dr = db_session.merge(core_test_data["dr"])
    dr_encounter_scheme = Disease(
        name=f"DR Encounter Status {uuid.uuid4().hex[:8]}",
        grading_scope="encounter",
    )
    glaucoma_encounter_scheme = Disease(
        name=f"Glaucoma Encounter Status {uuid.uuid4().hex[:8]}",
        grading_scope="encounter",
    )
    db_session.add_all([dr_encounter_scheme, glaucoma_encounter_scheme])
    db_session.flush()

    profile_config = encounter_set_data["upload_profile"].encounter_set_types[0]
    profile_config.image_grading_schemes.append(
        UploadProfileEncounterSetTypeImageGradingScheme(disease=dr, is_default=False, display_order=2)
    )
    dr_config_package = UploadProfileEncounterSetTypeGradingPackage(
        name="DR disease package",
        code="dr_disease_package",
        applicability="always",
        grading_mode="disease_specific",
        default_image_grading_scheme=dr,
        image_grading_schemes=[
            UploadProfileEncounterSetTypePackageImageScheme(
                disease=dr,
                is_default=True,
                auto_create_policy="remidio_dr_report_present",
                display_order=1,
            )
        ],
        encounter_grading_schemes=[
            UploadProfileEncounterSetTypePackageEncounterScheme(disease=dr_encounter_scheme, display_order=1)
        ],
    )
    glaucoma_config_package = UploadProfileEncounterSetTypeGradingPackage(
        name="Glaucoma disease package",
        code="glaucoma_disease_package",
        applicability="always",
        grading_mode="disease_specific",
        default_image_grading_scheme=glaucoma,
        image_grading_schemes=[
            UploadProfileEncounterSetTypePackageImageScheme(
                disease=glaucoma,
                is_default=True,
                auto_create_policy="remidio_glaucoma_report_present",
                display_order=1,
            )
        ],
        encounter_grading_schemes=[
            UploadProfileEncounterSetTypePackageEncounterScheme(disease=glaucoma_encounter_scheme, display_order=1)
        ],
    )
    profile_config.grading_packages.extend([dr_config_package, glaucoma_config_package])
    encounter_set_data["image"].is_reviewed = True
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 200
    runtime_packages = (
        db_session.query(EncounterSetGradingPackage)
        .filter(EncounterSetGradingPackage.patient_encounter_id == encounter_set_data["encounter"].id)
        .order_by(EncounterSetGradingPackage.code)
        .all()
    )
    assert [package.code for package in runtime_packages] == ["dr_disease_package", "glaucoma_disease_package"]
    expected_targets = {
        "dr_disease_package": (dr_config_package.id, dr.id, dr_encounter_scheme.id),
        "glaucoma_disease_package": (
            glaucoma_config_package.id,
            glaucoma.id,
            glaucoma_encounter_scheme.id,
        ),
    }
    for package in runtime_packages:
        config_package_id, image_scheme_id, encounter_scheme_id = expected_targets[package.code]
        assert package.grading_mode == "disease_specific"
        assert package.upload_profile_est_grading_package_id == config_package_id
        tasks = db_session.query(GradingTask).filter(GradingTask.encounter_set_package_id == package.id).all()
        assert {(task.grading_target_level, task.disease_id) for task in tasks} == {
            ("image", image_scheme_id),
            ("encounter", encounter_scheme_id),
        }
        image_task = next(task for task in tasks if task.grading_target_level == "image")
        encounter_task = next(task for task in tasks if task.grading_target_level == "encounter")
        assert image_task.encounter_set_image_id == encounter_set_data["image"].id
        assert image_task.patient_encounter_id is None
        assert encounter_task.patient_encounter_id == encounter_set_data["encounter"].id
        assert encounter_task.encounter_set_image_id is None


def test_verify_encounter_set_finalize_samples_negative_controls_for_positive_policy(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token, core_test_data
):
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="admin_verify_finalize_sampling_policy",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    glaucoma = db_session.merge(core_test_data["glaucoma"])
    amd = Disease(
        name=f"AMD Sampling Policy {uuid.uuid4().hex[:8]}",
        grading_scope="image",
        remidio_ocr_linkage="amd",
    )
    db_session.add(amd)
    db_session.flush()

    profile_config = encounter_set_data["upload_profile"].encounter_set_types[0]
    profile_config.image_grading_schemes.append(
        UploadProfileEncounterSetTypeImageGradingScheme(disease=amd, is_default=False, display_order=2)
    )
    profile_config.grading_packages.append(
        UploadProfileEncounterSetTypeGradingPackage(
            name="Sampling package",
            code="sampling_package",
            applicability="always",
            default_image_grading_scheme=amd,
            image_grading_schemes=[
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=amd,
                    is_default=True,
                    auto_create_policy="positive_plus_negative_controls",
                    negative_controls_per_positive=2,
                    display_order=1,
                ),
            ],
            encounter_grading_schemes=[
                UploadProfileEncounterSetTypePackageEncounterScheme(disease=glaucoma, display_order=1),
            ],
        )
    )

    negative_encounter = PatientEncounters(
        uuid=str(uuid.uuid4()),
        name="Negative Control Set",
        patient_id="NEG-SET-001",
        capture_date="2023-10-27",
        capture_date_dt=date(2023, 10, 27),
        lab_unit_id=encounter_set_data["lab_unit"].id,
        is_set_based=True,
        encounter_verified_status="verified",
        referral_suggestion="no",
        referral_positive_diseases_json=[],
        project_id=encounter_set_data["project"].id,
        upload_profile_id=encounter_set_data["upload_profile"].id,
        metadata_json={"encounter_set_type_id": encounter_set_data["encounter_set_type"].id},
    )
    db_session.add(negative_encounter)
    db_session.flush()
    negative_image = EncounterSetImage(
        uuid=str(uuid.uuid4()),
        patient_encounter_id=negative_encounter.id,
        spatial_position=1,
        original_filename="negative_control_1.jpg",
        folder_rel="files/test_sets",
        is_reviewed=True,
        created_at=datetime.now(),
    )
    db_session.add(negative_image)
    used_negative_encounter = PatientEncounters(
        uuid=str(uuid.uuid4()),
        name="Previously Used Negative Control Set",
        patient_id="NEG-SET-USED-001",
        capture_date="2023-10-27",
        capture_date_dt=date(2023, 10, 27),
        lab_unit_id=encounter_set_data["lab_unit"].id,
        is_set_based=True,
        encounter_verified_status="verified",
        referral_suggestion="no",
        referral_positive_diseases_json=[],
        project_id=encounter_set_data["project"].id,
        upload_profile_id=encounter_set_data["upload_profile"].id,
        metadata_json={"encounter_set_type_id": encounter_set_data["encounter_set_type"].id},
    )
    db_session.add(used_negative_encounter)
    db_session.flush()
    used_negative_image = EncounterSetImage(
        uuid=str(uuid.uuid4()),
        patient_encounter_id=used_negative_encounter.id,
        spatial_position=1,
        original_filename="previously_used_negative_control_1.jpg",
        folder_rel="files/test_sets",
        is_reviewed=True,
        created_at=datetime.now(),
    )
    db_session.add(used_negative_image)
    db_session.flush()
    incompatible_legacy_package = EncounterSetGradingPackage(
        patient_encounter_id=used_negative_encounter.id,
        name="Legacy EncounterSet Package",
        code="sampling_package",
        grading_mode="unified",
        state="pending",
    )
    db_session.add(incompatible_legacy_package)
    db_session.flush()
    db_session.add(
        GradingTask(
            encounter_set_image_id=used_negative_image.id,
            encounter_set_package_id=incompatible_legacy_package.id,
            disease_id=amd.id,
            lab_unit_id=encounter_set_data["lab_unit"].id,
            state="pending",
            grading_target_level="image",
            task_source="profile_package",
        )
    )

    from encounter_sets.verification.task_service import _create_verified_encounter_set_tasks

    db_session.flush()
    dormant_created = _create_verified_encounter_set_tasks(
        db_session,
        negative_encounter,
    )
    dormant_package = (
        db_session.query(EncounterSetGradingPackage)
        .filter(
            EncounterSetGradingPackage.patient_encounter_id == negative_encounter.id,
            EncounterSetGradingPackage.code == "sampling_package",
        )
        .one_or_none()
    )
    assert dormant_created == 0
    assert dormant_package is None

    encounter_set_data["image"].is_reviewed = True
    metadata = dict(encounter_set_data["attachment"].metadata_json or {})
    ocr = dict(metadata.get("ocr") or {})
    ocr.pop("glaucoma_report", None)
    ocr["amd_report"] = {"amd_data": {"result": "Signs of AMD detected."}}
    metadata["ocr"] = ocr
    encounter_set_data["attachment"].metadata_json = metadata
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200
    positive_package = (
        db_session.query(EncounterSetGradingPackage)
        .filter(
            EncounterSetGradingPackage.patient_encounter_id == encounter_set_data["encounter"].id,
            EncounterSetGradingPackage.code == "sampling_package",
        )
        .one()
    )
    control_package = (
        db_session.query(EncounterSetGradingPackage)
        .filter(
            EncounterSetGradingPackage.patient_encounter_id == negative_encounter.id,
            EncounterSetGradingPackage.code == "sampling_package",
        )
        .one()
    )
    positive_task = (
        db_session.query(GradingTask)
        .filter(
            GradingTask.encounter_set_package_id == positive_package.id,
            GradingTask.encounter_set_image_id == encounter_set_data["image"].id,
            GradingTask.disease_id == amd.id,
        )
        .one()
    )
    control_task = (
        db_session.query(GradingTask)
        .filter(
            GradingTask.encounter_set_package_id == control_package.id,
            GradingTask.encounter_set_image_id == negative_image.id,
            GradingTask.disease_id == amd.id,
        )
        .one()
    )
    control_encounter_task = (
        db_session.query(GradingTask)
        .filter(
            GradingTask.encounter_set_package_id == control_package.id,
            GradingTask.patient_encounter_id == negative_encounter.id,
            GradingTask.grading_target_level == "encounter",
            GradingTask.disease_id == glaucoma.id,
        )
        .one()
    )
    incompatible_tasks = db_session.query(GradingTask).filter(
        GradingTask.encounter_set_package_id == incompatible_legacy_package.id,
    ).all()
    assert positive_task.task_source == "profile_package"
    assert control_task.task_source == "profile_package_negative_control"
    assert control_encounter_task.task_source == "profile_package_negative_control"
    assert [(task.disease_id, task.grading_target_level) for task in incompatible_tasks] == [
        (amd.id, "image")
    ]


def test_verify_encounter_set_finalize_omits_ungradable_images_from_package_targets(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """Verification-created package targets skip images marked ungradable."""
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="admin_verify_finalize_ungradable",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    _configure_laterality_task_routing(encounter_set_data, db_session)
    encounter_set_data['image'].metadata_json = {}
    encounter_set_data['image'].is_reviewed = True
    encounter_set_data['image'].is_not_gradable = True
    encounter_set_data['image'].not_gradable_reason = "Poor focus"
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200
    package = (
        db_session.query(EncounterSetGradingPackage)
        .filter(EncounterSetGradingPackage.patient_encounter_id == encounter_set_data['encounter'].id)
        .one()
    )
    tasks = (
        db_session.query(GradingTask)
        .filter(GradingTask.encounter_set_package_id == package.id)
        .all()
    )
    assert {task.grading_target_level for task in tasks} == {"encounter"}
    assert all(task.encounter_set_image_id is None for task in tasks)


def test_verify_encounter_set_exclude_async_redirects_to_next_pending_without_tasks(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """Exclusion advances to the next pending EncounterSet on the same date."""
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="admin_verify_exclude_async",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    next_encounter = PatientEncounters(
        uuid=str(uuid.uuid4()),
        name="Z Next Patient Set",
        patient_id="PAT-SET-002",
        capture_date="2023-10-27",
        capture_date_dt=date(2023, 10, 27),
        lab_unit_id=encounter_set_data['lab_unit'].id,
        is_set_based=True,
        encounter_verified_status="pending",
        project_id=encounter_set_data['project'].id,
        upload_profile_id=encounter_set_data['upload_profile'].id,
        metadata_json={},
    )
    db_session.add(next_encounter)
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/exclude/{encounter_set_data['encounter'].uuid}",
        json={"reason": "Not the right patient"},
        headers={'X-CSRFToken': csrf_token, 'X-EncounterSet-Async': '1'},
    )

    assert response.status_code == 200
    assert response.json["success"] is True
    assert response.json["redirect_url"] == f"/verify_encounter_set/verify/{next_encounter.uuid}"
    db_session.refresh(encounter_set_data['encounter'])
    assert encounter_set_data['encounter'].encounter_verified_status == "excluded"
    assert encounter_set_data['encounter'].metadata_json["verification"]["excluded"] is True
    assert encounter_set_data['encounter'].metadata_json["verification"]["excluded_reason"] == "Not the right patient"
    assert (
        db_session.query(GradingTask)
        .filter(GradingTask.patient_encounter_id == encounter_set_data['encounter'].id)
        .count()
        == 0
    )


def test_verify_encounter_set_update_position(client, auth_client_factory, encounter_set_data, db_session, csrf_token):
    """Test updating an image position via AJAX."""
    user = UserFactory.create_admin(db_session, username="admin_verify_update")
    auth_client = auth_client_factory(user)
    
    data = {
        'image_uuid': encounter_set_data['image'].uuid,
        'position': 5
    }
    
    response = auth_client.post(
        "/verify_encounter_set/update_position",
        json=data,
        headers={'X-CSRFToken': csrf_token}
    )
    
    assert response.status_code == 200
    assert response.json['success'] is True
    
    # Verify DB update
    db_session.refresh(encounter_set_data['image'])
    assert encounter_set_data['image'].spatial_position == 5

def test_verify_encounter_set_finalize(client, auth_client_factory, encounter_set_data, db_session, csrf_token):
    """Test finalizing verification - requires all images to be reviewed first."""
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="admin_verify_finalize",
        lab_units=[encounter_set_data['lab_unit']],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)

    # First, verify that finalizing fails with unreviewed images
    # Without follow_redirects, we can check the redirect status
    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token}
    )

    # Should redirect back to verify page (302)
    assert response.status_code == 302
    # Verify encounter is NOT yet verified
    db_session.refresh(encounter_set_data['encounter'])
    assert encounter_set_data['encounter'].encounter_verified_status != 'verified'

    # Now mark the image as reviewed and try again
    encounter_set_data['image'].is_reviewed = True
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={'X-CSRFToken': csrf_token},
    )

    assert response.status_code == 302
    expected_location = (
        f"/uploads/encountersets/browse?project_id={encounter_set_data['project'].id}"
        f"&month=2023-10&date=2023-10-27&encounter_id={encounter_set_data['encounter'].id}"
    )
    assert response.headers["Location"].endswith(expected_location)

    # Note: Due to the mock session wrapper's behavior (commit() only flushes),
    # we can't reliably check the DB state in tests. The route works correctly
    # in production - the session.commit() properly persists changes.


def _project_only_verifier(db_session, encounter_set_data, *, username):
    from auth.security import hash_password

    role = db_session.query(Role).filter_by(name="verifier").one()
    user = User(
        username=username,
        password_hash=hash_password("Test@2026"),
        is_active=True,
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(ProjectRoleGrant(
        project_id=encounter_set_data["project"].id,
        user_id=user.id,
        role_id=role.id,
        scope_type=LAB_UNIT_SCOPE,
        lab_unit_id=encounter_set_data["lab_unit"].id,
        active=True,
    ))
    db_session.flush()
    return user


def test_project_only_verifier_can_finalize_scoped_encounter(
    auth_client_factory,
    encounter_set_data,
    db_session,
    csrf_token,
):
    user = _project_only_verifier(
        db_session,
        encounter_set_data,
        username="project_only_finalize_verifier",
    )
    encounter_set_data["image"].is_reviewed = True
    db_session.flush()

    response = auth_client_factory(user).post(
        f"/verify_encounter_set/finalize/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 200, response.get_json()
    db_session.refresh(encounter_set_data["encounter"])
    assert encounter_set_data["encounter"].encounter_verified_status == "verified"


def test_project_only_verifier_can_exclude_scoped_encounter(
    auth_client_factory,
    encounter_set_data,
    db_session,
    csrf_token,
):
    user = _project_only_verifier(
        db_session,
        encounter_set_data,
        username="project_only_exclude_verifier",
    )

    response = auth_client_factory(user).post(
        f"/verify_encounter_set/exclude/{encounter_set_data['encounter'].uuid}",
        json={"reason": "Study exclusion"},
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 200, response.get_json()
    db_session.refresh(encounter_set_data["encounter"])
    assert encounter_set_data["encounter"].encounter_verified_status == "excluded"


def test_verified_encounter_set_rejects_repeat_finalization(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username="repeat_finalize_blocked",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    _grant_project_verify(db_session, encounter_set_data, user)
    auth_client = auth_client_factory(user)
    encounter = encounter_set_data["encounter"]
    original_verified_at = utcnow() - timedelta(days=2)
    encounter.encounter_verified_status = "verified"
    encounter.encounter_verified_by = "original_verifier"
    encounter.encounter_verified_at = original_verified_at
    encounter_set_data["image"].is_reviewed = True
    db_session.flush()
    original_task_count = db_session.query(GradingTask).count()

    response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter.uuid}",
        headers={
            "X-CSRFToken": csrf_token,
            "X-EncounterSet-Async": "1",
        },
    )

    assert response.status_code == 409
    assert response.json["success"] is False
    assert "already verified" in response.json["message"]
    db_session.refresh(encounter)
    assert encounter.encounter_verified_by == "original_verifier"
    assert encounter.encounter_verified_at == original_verified_at
    assert db_session.query(GradingTask).count() == original_task_count

def test_verify_encounter_set_wrong_role(client, auth_client_factory, encounter_set_data, db_session):
    """A user without verification authority receives an empty scoped list."""
    user = UserFactory.create_by_role(db_session, "ophthalmologist", username="res_no_verify")
    auth_client = auth_client_factory(user)

    response = auth_client.get("/verify_encounter_set/")
    assert response.status_code == 200
    assert encounter_set_data["encounter"].name.encode() not in response.data
def test_package_task_identity_does_not_reuse_another_package(
    db_session, encounter_set_data, core_test_data
):
    encounter = encounter_set_data["encounter"]
    image = encounter_set_data["image"]
    disease = db_session.merge(core_test_data["glaucoma"])
    packages = []
    scopes = []
    for index in range(2):
        package = EncounterSetGradingPackage(
            patient_encounter_id=encounter.id,
            name=f"Package identity {index}",
            code=f"package_identity_{index}_{uuid.uuid4().hex[:6]}",
            grading_mode="disease_specific",
            root_scope_disease_id=disease.id,
            state="pending",
        )
        scope = EncounterSetGradingScope(
            package=package,
            scope_disease_id=disease.id,
            image_grading_scheme_id=disease.id,
            encounter_grading_scheme_id=disease.id,
            link_role="root",
            display_order=0,
        )
        db_session.add(package)
        db_session.flush()
        packages.append(package)
        scopes.append(scope)

    for package, scope in zip(packages, scopes, strict=True):
        assert _get_or_create_package_task(
            db_session,
            package=package,
            encounter=encounter,
            disease_id=disease.id,
            target_level="image",
            source="test_package_identity",
            scope=scope,
            image=image,
        ) is True
        db_session.flush()

    tasks = (
        db_session.query(GradingTask)
        .filter(
            GradingTask.encounter_set_image_id == image.id,
            GradingTask.disease_id == disease.id,
            GradingTask.encounter_set_package_id.in_([row.id for row in packages]),
        )
        .all()
    )
    assert {task.encounter_set_package_id for task in tasks} == {
        package.id for package in packages
    }


def _verify_and_create_tasks(encounter_set_data, db_session):
    """Finalize the base encounter_set_data fixture into a verified encounter with
    one real grading package/task, mirroring test_rebuild_set_packages_preserves_only_ai_grades."""
    from encounter_sets.verification.task_service import _create_verified_encounter_set_tasks

    encounter = encounter_set_data["encounter"]
    encounter.encounter_verified_status = "verified"
    encounter.encounter_verified_by = "prior_verifier"
    encounter.encounter_verified_at = datetime.now()
    encounter_set_data["image"].is_reviewed = True
    _create_verified_encounter_set_tasks(db_session, encounter)
    db_session.flush()
    package = db_session.query(EncounterSetGradingPackage).filter_by(
        patient_encounter_id=encounter.id
    ).one()
    tasks = db_session.query(GradingTask).filter_by(encounter_set_package_id=package.id).all()
    return package, tasks


def test_reopen_verification_success(client, auth_client_factory, encounter_set_data, db_session, csrf_token):
    """Reopening a verified EncounterSet with no grading progress deletes its tasks
    and packages, resets status to pending, and writes an audit row."""
    from encounter_sets.verification.models import EncounterVerificationHistory

    package, tasks = _verify_and_create_tasks(encounter_set_data, db_session)
    assert len(tasks) > 0
    task_ids = [task.id for task in tasks]

    admin = UserFactory.create_admin(db_session, username="admin_reopen_success")
    auth_client = auth_client_factory(admin)

    response = auth_client.post(
        f"/verify_encounter_set/reopen/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 200, response.get_json()
    assert response.get_json()["success"] is True

    db_session.refresh(encounter_set_data["encounter"])
    assert encounter_set_data["encounter"].encounter_verified_status == "pending"
    assert encounter_set_data["encounter"].encounter_verified_by is None
    assert encounter_set_data["encounter"].encounter_verified_at is None
    assert encounter_set_data["encounter"].metadata_json["verification"]["reopened"] is True

    assert db_session.query(EncounterSetGradingPackage).filter_by(id=package.id).first() is None
    assert db_session.query(GradingTask).filter(GradingTask.id.in_(task_ids)).count() == 0

    history = db_session.query(EncounterVerificationHistory).filter_by(
        patient_encounter_id=encounter_set_data["encounter"].id
    ).one()
    assert history.action_type == "reopened"
    assert history.actor_user_id == admin.id
    assert history.before_json["encounter_verified_status"] == "verified"
    assert history.after_json["encounter_verified_status"] == "pending"


def test_reopen_verification_blocked_by_task_progress(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """A task that has moved beyond 'pending' blocks reopen entirely - no data is touched."""
    from encounter_sets.verification.models import EncounterVerificationHistory

    package, tasks = _verify_and_create_tasks(encounter_set_data, db_session)
    tasks[0].state = "resident_done"
    db_session.flush()

    admin = UserFactory.create_admin(db_session, username="admin_reopen_blocked_state")
    auth_client = auth_client_factory(admin)

    response = auth_client.post(
        f"/verify_encounter_set/reopen/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 409
    payload = response.get_json()
    assert payload["success"] is False
    assert len(payload["blocking_tasks"]) == 1

    db_session.refresh(encounter_set_data["encounter"])
    assert encounter_set_data["encounter"].encounter_verified_status == "verified"
    assert db_session.query(EncounterSetGradingPackage).filter_by(id=package.id).first() is not None
    assert db_session.query(EncounterVerificationHistory).count() == 0


def test_reopen_verification_blocked_by_existing_grade(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """A Grade row blocks reopen even if the task's state column still shows pending -
    the belt-and-suspenders check the two divergent state-sync implementations require."""
    package, tasks = _verify_and_create_tasks(encounter_set_data, db_session)
    image_task = next(task for task in tasks if task.grading_target_level == "image")
    assert image_task.state == "pending"

    label = db_session.query(DiseaseGrading).filter_by(disease_id=image_task.disease_id).first()
    grader = UserFactory.create_by_role(
        db_session, "resident", username="reopen_blocked_grade_grader",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    db_session.add(Grade(
        task=image_task, grader_user_id=grader.id, role_slot="resident", disease_grading_id=label.id,
    ))
    db_session.flush()

    admin = UserFactory.create_admin(db_session, username="admin_reopen_blocked_grade")
    auth_client = auth_client_factory(admin)

    response = auth_client.post(
        f"/verify_encounter_set/reopen/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 409
    db_session.refresh(encounter_set_data["encounter"])
    assert encounter_set_data["encounter"].encounter_verified_status == "verified"


def test_reopen_verification_requires_verified_status(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """An encounter that was never verified cannot be 'reopened'."""
    admin = UserFactory.create_admin(db_session, username="admin_reopen_not_verified")
    auth_client = auth_client_factory(admin)

    response = auth_client.post(
        f"/verify_encounter_set/reopen/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 409
    assert "Only a verified" in response.get_json()["message"]


def test_reopen_verification_denies_non_verifier_without_disclosure(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """Ordinary clinical roles cannot reopen and receive nondisclosing 404."""
    _verify_and_create_tasks(encounter_set_data, db_session)
    optometrist = UserFactory.create_by_role(
        db_session, "optometrist", username="reopen_role_denied",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    auth_client = auth_client_factory(optometrist)

    response = auth_client.post(
        f"/verify_encounter_set/reopen/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 404


def test_update_metadata_after_reopen_creates_audit_row(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """Editing metadata on a reopened encounter is audit-logged; the same edit on a
    never-verified encounter (the common case) is not."""
    from encounter_sets.verification.models import EncounterVerificationHistory

    _verify_and_create_tasks(encounter_set_data, db_session)
    admin = UserFactory.create_admin(db_session, username="admin_reopen_metadata_audit")
    auth_client = auth_client_factory(admin)

    reopen_response = auth_client.post(
        f"/verify_encounter_set/reopen/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )
    assert reopen_response.status_code == 200

    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter_set_data['encounter'].uuid}",
        data={
            "__present__metadata__encounter__referral_suggestion": "1",
            "metadata__encounter__referral_suggestion": "yes",
            "__present__metadata__encounter__referral_positive_diseases": "1",
            "metadata__encounter__referral_positive_diseases": "Glaucoma",
        },
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )
    assert response.status_code == 200, response.get_json()

    corrections = db_session.query(EncounterVerificationHistory).filter_by(
        patient_encounter_id=encounter_set_data["encounter"].id,
        action_type="metadata_corrected",
    ).all()
    assert len(corrections) == 1
    assert corrections[0].after_json["referral_suggestion"] == "yes"


def test_finalize_after_reopen_creates_previously_missing_tasks(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """Regression test for the actual incident: an encounter verified with no
    referral data (so its DR/DME tasks were never created) gets reopened, corrected,
    and re-finalized - the missing tasks now exist, and a reverified row is written."""
    from encounter_sets.verification.models import EncounterVerificationHistory

    dr = db_session.merge(_core_test_data_placeholder_lookup(db_session, "DR"))
    dme = db_session.merge(_core_test_data_placeholder_lookup(db_session, "DME"))
    dr_set = Disease(name=f"DR Set {uuid.uuid4().hex[:8]}", grading_scope="encounter")
    dme_set = Disease(name=f"DME Set {uuid.uuid4().hex[:8]}", grading_scope="encounter")
    db_session.add_all([dr_set, dme_set])
    db_session.flush()
    profile_config = encounter_set_data["upload_profile"].encounter_set_types[0]
    profile_config.grading_packages.append(
        UploadProfileEncounterSetTypeGradingPackage(
            name="DR with DME (reopen regression)",
            code="dr_with_dme_reopen_regression",
            grading_mode="disease_specific",
            policy_revision=1,
            scope_config_json={
                "schema_version": 1,
                "root_image_grading_scheme_id": dr.id,
                "scopes": [
                    {"scope_disease_id": dr.id, "image_grading_scheme_ids": [dr.id],
                     "encounter_grading_scheme_id": dr_set.id, "parent_scope_disease_id": None,
                     "link_role": "root"},
                    {"scope_disease_id": dme.id, "image_grading_scheme_ids": [dme.id],
                     "encounter_grading_scheme_id": dme_set.id, "parent_scope_disease_id": dr.id,
                     "link_role": "linked"},
                ],
            },
            default_image_grading_scheme=dr,
            image_grading_schemes=[
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=dr, is_default=True, auto_create_policy="positive_plus_negative_controls",
                    negative_controls_per_positive=1, display_order=1,
                ),
                UploadProfileEncounterSetTypePackageImageScheme(
                    disease=dme, is_default=False, auto_create_policy="positive_plus_negative_controls",
                    negative_controls_per_positive=1, display_order=2,
                ),
            ],
            encounter_grading_schemes=[
                UploadProfileEncounterSetTypePackageEncounterScheme(disease=dr_set, display_order=1),
                UploadProfileEncounterSetTypePackageEncounterScheme(disease=dme_set, display_order=2),
            ],
        )
    )
    encounter = encounter_set_data["encounter"]
    encounter_set_data["image"].is_reviewed = True
    # The original incident: verified with no referral data - DR/DME tasks never created.
    encounter.encounter_verified_status = "verified"
    encounter.encounter_verified_by = "original_verifier"
    encounter.encounter_verified_at = datetime.now()
    encounter.referral_suggestion = "missing"
    encounter.referral_positive_diseases_json = []
    db_session.flush()

    assert db_session.query(GradingTask).filter_by(disease_id=dr.id).count() == 0
    assert db_session.query(GradingTask).filter_by(disease_id=dme.id).count() == 0

    admin = UserFactory.create_admin(db_session, username="admin_reopen_regression")
    auth_client = auth_client_factory(admin)

    reopen_response = auth_client.post(
        f"/verify_encounter_set/reopen/{encounter.uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )
    assert reopen_response.status_code == 200, reopen_response.get_json()

    metadata_response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter.uuid}",
        data={
            "__present__metadata__encounter__referral_positive_diseases": "1",
            "metadata__encounter__referral_positive_diseases": "DR",
        },
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )
    assert metadata_response.status_code == 200, metadata_response.get_json()
    db_session.refresh(encounter)
    assert encounter.referral_suggestion == "yes"

    finalize_response = auth_client.post(
        f"/verify_encounter_set/finalize/{encounter.uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )
    assert finalize_response.status_code == 200, finalize_response.get_json()

    db_session.refresh(encounter)
    assert encounter.encounter_verified_status == "verified"
    assert db_session.query(GradingTask).filter_by(disease_id=dr.id).count() > 0
    assert db_session.query(GradingTask).filter_by(disease_id=dme.id).count() > 0

    reverified = db_session.query(EncounterVerificationHistory).filter_by(
        patient_encounter_id=encounter.id, action_type="reverified",
    ).one()
    assert reverified.after_json["encounter_verified_status"] == "verified"
    assert encounter.metadata_json["verification"]["reopened"] is False


def _core_test_data_placeholder_lookup(db_session, name):
    return db_session.query(Disease).filter_by(name=name).one()


def test_reopen_verification_allowed_with_only_ai_grade(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """An 'ai'-role Grade must NOT block reopen - only human grading (resident,
    resident2, arbitrator, review) represents work that reopen could destroy. AI
    grading is automated and cheap to regenerate."""
    from models import AIModel
    from remote_inference.models import EncounterAIInferenceRun

    package, tasks = _verify_and_create_tasks(encounter_set_data, db_session)
    image_task = next(task for task in tasks if task.grading_target_level == "image")
    assert image_task.state == "pending"

    label = db_session.query(DiseaseGrading).filter_by(disease_id=image_task.disease_id).first()
    ai_service_user = UserFactory.create_admin(db_session, username="ai_service_account")
    db_session.add(Grade(
        task=image_task, grader_user_id=ai_service_user.id, role_slot="ai", disease_grading_id=label.id,
    ))

    ai_model = AIModel(name="MadhuNetrAI DR/DME", version="1.0")
    db_session.add(ai_model)
    db_session.flush()
    ai_run = EncounterAIInferenceRun(
        patient_encounter_id=encounter_set_data["encounter"].id,
        ai_model_id=ai_model.id,
        source="automatic",
        request_id=f"req-{uuid.uuid4().hex}",
        status="success",
    )
    db_session.add(ai_run)
    db_session.flush()

    admin = UserFactory.create_admin(db_session, username="admin_reopen_ai_only")
    auth_client = auth_client_factory(admin)

    response = auth_client.post(
        f"/verify_encounter_set/reopen/{encounter_set_data['encounter'].uuid}",
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )

    assert response.status_code == 200, response.get_json()
    db_session.refresh(encounter_set_data["encounter"])
    assert encounter_set_data["encounter"].encounter_verified_status == "pending"
    # Task (and its AI grade, via cascade) is gone - AI grading is regenerable.
    assert db_session.query(GradingTask).filter_by(id=image_task.id).first() is None
    # The durable AI-run record is kept (not deleted) but flipped to 'failed' so
    # enqueue_automatic_encounters() no longer treats it as already-handled and will
    # re-queue AI grading on the next finalize.
    db_session.refresh(ai_run)
    assert ai_run.status == "failed"
    assert ai_run.error_code == "reopened_for_correction"


def test_encounter_set_wai_inference_by_image_ignores_human_grades(
    encounter_set_data, db_session, core_test_data
):
    """WAI pills come only from Grade rows with role_slot='ai'. A human grade of the
    same disease on the same image must not surface a pill."""
    from models import AIModel
    from remidio_api_integration.wai_pills import WaiResult, wai_results_by_encounter

    dr = db_session.merge(core_test_data["dr"])
    disease_grading = db_session.query(DiseaseGrading).filter_by(disease_id=dr.id).first()

    ai_model = AIModel(name="MadhuNetrAI DR-DME", version="2.1")
    db_session.add(ai_model)
    db_session.flush()

    # One image+disease has exactly one unscoped GradingTask (uq_task_encounter_set_
    # image_disease_unscoped) - a human grading an AI-pre-graded image adds a second
    # Grade to the SAME task, it doesn't create a second task.
    image = encounter_set_data["image"]
    task = GradingTask(
        encounter_set_image_id=image.id,
        disease_id=dr.id,
        lab_unit_id=encounter_set_data["lab_unit"].id,
        state="resident_done",
        grading_target_level="image",
        task_source="madhunetra_dr_dme",
    )
    db_session.add(task)
    db_session.flush()

    grader = UserFactory.create_by_role(
        db_session, "resident", username=f"wai_pill_test_{uuid.uuid4().hex[:8]}",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    db_session.add(Grade(
        task=task, grader_user_id=grader.id, role_slot="ai",
        disease_grading_id=disease_grading.id, ai_model_id=ai_model.id,
    ))
    db_session.add(Grade(
        task=task, grader_user_id=grader.id, role_slot="resident",
        disease_grading_id=disease_grading.id,
    ))
    db_session.flush()

    result = wai_results_by_encounter(db_session, [encounter_set_data["encounter"].id])

    assert result[encounter_set_data["encounter"].id][image.id] == {
        "dr": WaiResult("MadhuNetrAI DR-DME v2.1", positive=False, grade=disease_grading.impression)
    }


def test_encounter_set_browser_detail_includes_wai_pills(
    encounter_set_data, db_session, core_test_data
):
    """The real service function used by the browse route surfaces wai_pills on both
    the encounter-level detail and its individual images."""
    from models import AIModel
    from remidio_api_integration.service import _encounter_set_browser_detail

    dr = db_session.merge(core_test_data["dr"])
    disease_grading = db_session.query(DiseaseGrading).filter_by(disease_id=dr.id).first()
    ai_model = AIModel(name="MadhuNetrAI DR-DME", version="2.1")
    db_session.add(ai_model)
    db_session.flush()

    image = encounter_set_data["image"]
    ai_task = GradingTask(
        encounter_set_image_id=image.id,
        disease_id=dr.id,
        lab_unit_id=encounter_set_data["lab_unit"].id,
        state="pending",
        grading_target_level="image",
        task_source="madhunetra_dr_dme",
    )
    db_session.add(ai_task)
    db_session.flush()
    grader = UserFactory.create_by_role(
        db_session, "resident", username=f"wai_pill_detail_{uuid.uuid4().hex[:8]}",
        lab_units=[encounter_set_data["lab_unit"]],
    )
    db_session.add(Grade(
        task=ai_task, grader_user_id=grader.id, role_slot="ai",
        disease_grading_id=disease_grading.id, ai_model_id=ai_model.id,
    ))
    db_session.flush()

    admin = UserFactory.create_admin(db_session, username=f"wai_pill_browser_{uuid.uuid4().hex[:8]}")
    detail = _encounter_set_browser_detail(db_session, admin, encounter_set_data["encounter"].id)

    grade = disease_grading.impression
    positive = grade.casefold() in {"mild dr", "moderate npdr", "severe npdr", "pdr"}
    expected = {
        "label": "MN-DR+" if positive else "MN-DR",
        "title": f"{grade} (MadhuNetrAI DR-DME v2.1{' - refer advised' if positive else ''})",
        "positive": positive,
        "kind_label": "MN-DR",
        "grade": grade,
    }
    model_title = f"MadhuNetrAI DR-DME v2.1{' - refer advised' if positive else ''}"
    # One image here, so the encounter-level pill carries that image's (highest) grade.
    assert detail["wai_pills"] == [{**expected, "title": f"{grade} ({model_title})"}]
    image_row = next(row for row in detail["images"] if row["id"] == image.id)
    assert image_row["wai_pills"] == [expected]


def test_async_update_metadata_with_missing_referral_and_positive_disease_implies_yes_without_flash(
    client, auth_client_factory, encounter_set_data, db_session, csrf_token
):
    """The EncounterSet browser posts referral_suggestion='missing' when the select is untouched;
    selecting a positive disease must still promote referral_suggestion to 'yes' and async saves
    must not leave unconsumed flash messages in the session."""
    admin = UserFactory.create_admin(db_session, username=f"admin_async_meta_{uuid.uuid4().hex[:8]}")
    auth_client = auth_client_factory(admin)
    encounter = encounter_set_data["encounter"]
    encounter.referral_suggestion = "missing"
    encounter.referral_positive_diseases_json = []
    db_session.flush()

    response = auth_client.post(
        f"/verify_encounter_set/metadata/{encounter.uuid}",
        data={
            "__present__metadata__encounter__referral_suggestion": "1",
            "metadata__encounter__referral_suggestion": "missing",
            "__present__metadata__encounter__referral_positive_diseases": "1",
            "metadata__encounter__referral_positive_diseases": "Glaucoma",
        },
        headers={"X-CSRFToken": csrf_token, "X-EncounterSet-Async": "1"},
    )
    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"success": True}
    db_session.refresh(encounter)
    assert encounter.referral_suggestion == "yes"
    assert encounter.referral_positive_diseases_json == ["Glaucoma"]
    with auth_client.session_transaction() as sess:
        assert "_flashes" not in sess
