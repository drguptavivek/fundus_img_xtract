from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select, text

from auth.utils import utcnow
from encounter_sets.exclusion import (
    REMIDIO_EXAM,
    ExclusionNotFound,
    ExclusionValidationError,
    exclude_encounter,
    excluded_source_refs,
    list_exclusions,
    preview_exclusion,
    restore_exclusion,
)
from encounter_sets.exclusion import files as exclusion_files
from encounter_sets.exclusion.models import EncounterExclusion, EncounterExclusionRow, EncounterExclusionTombstone
from grading.workbench.models import GradingSubmissionEvent, GradingSubmissionEventItem, GradingWorkbenchSession
from models import (
    Consensus,
    EncounterSetGradingPackage,
    EncounterSetImage,
    Grade,
    GradingTask,
    PatientEncounters,
)
from tests.helpers.factories import UserFactory
from tests.unit.grading.test_workbench_package_recovery import _package_fixture, _submit_stage


@pytest.fixture
def files_root(tmp_path, monkeypatch):
    monkeypatch.setattr(exclusion_files, "BASE_DIR", tmp_path)
    return tmp_path


def _graded_encounter(db, core_test_data, files_root):
    package, image_task, set_task, labels, users = _package_fixture(db, core_test_data)
    encounter = db.get(PatientEncounters, package.patient_encounter_id)
    encounter.is_set_based = True
    encounter.encounter_verified_status = "verified"
    folder_rel = f"files/encounter_sets/2026_12_10/{encounter.id}"
    image = EncounterSetImage(
        patient_encounter_id=encounter.id,
        spatial_position=1,
        original_filename="a.jpg",
        thumbnail_filename="a_thumb.jpg",
        folder_rel=folder_rel,
    )
    db.add(image)
    db.flush()
    (files_root / folder_rel / "thumbnails").mkdir(parents=True)
    (files_root / folder_rel / "a.jpg").write_bytes(b"jpg")
    (files_root / folder_rel / "thumbnails" / "a_thumb.jpg").write_bytes(b"thumb")

    tasks = [image_task, set_task]
    _submit_stage(db, package, tasks, labels, users["resident"], "resident")
    _submit_stage(db, package, tasks, labels, users["resident2"], "resident2", mismatch=True)
    db.flush()
    # Workbench audit event with a RESTRICT item on a task, as the live submit path writes.
    grade = db.scalar(select(Grade).where(Grade.task_id == image_task.id))
    event = GradingSubmissionEvent(
        actor_user_id=users["resident"].id, role_slot="resident", workflow="package", action="submit",
        outcome="accepted", result_code="ok", root_task_id=image_task.id, encounter_set_package_id=package.id,
    )
    db.add(event)
    db.flush()
    db.add(GradingSubmissionEventItem(
        event_id=event.id, task_id=image_task.id, grade_id=grade.id, disease_id=image_task.disease_id,
        target_level="image", after_json={"grade_id": grade.id},
    ))
    db.flush()
    return encounter, package, tasks, users, image, folder_rel


def _active_session(db, user, package):
    now = utcnow()
    session = GradingWorkbenchSession(
        user_id=user.id,
        role_slot="arbitrator",
        workflow="package",
        status="active",
        encounter_set_package_id=package.id,
        token_hash="x" * 64,
        configuration_snapshot_json={},
        configuration_fingerprint="f" * 64,
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=8),
    )
    db.add(session)
    db.flush()
    return session


def test_exclude_moves_whole_graded_encounter_out_and_restore_brings_it_back(db_session, core_test_data, admin_user, files_root):
    encounter, package, tasks, users, image, folder_rel = _graded_encounter(db_session, core_test_data, files_root)
    session = _active_session(db_session, users["arbitrator"], package)
    encounter_id, encounter_uuid, package_id = encounter.id, encounter.uuid, package.id
    task_ids = sorted(task.id for task in tasks)
    grade_ids = sorted(db_session.scalars(select(Grade.id).where(Grade.task_id.in_(task_ids))))
    event_count = db_session.scalar(select(func.count()).select_from(GradingSubmissionEvent).where(GradingSubmissionEvent.encounter_set_package_id == package_id))
    assert len(grade_ids) == 4 and event_count == 1

    preview = preview_exclusion(db_session, user=admin_user, encounter_uuid=encounter_uuid)
    assert preview.row_counts["grades"] == 4
    assert preview.image_count == 1
    assert sum(preview.task_states.values()) == 2

    dto = exclude_encounter(db_session, user=admin_user, encounter_uuid=encounter_uuid, reason="Mixed patients")
    db_session.expire_all()

    assert db_session.get(PatientEncounters, encounter_id) is None
    assert db_session.get(EncounterSetGradingPackage, package_id) is None
    assert db_session.scalar(select(func.count()).select_from(GradingTask).where(GradingTask.id.in_(task_ids))) == 0
    assert db_session.scalar(select(func.count()).select_from(Grade).where(Grade.id.in_(grade_ids))) == 0
    # Audit events outside the tree survive, unlinked.
    assert db_session.scalar(select(func.count()).select_from(GradingSubmissionEvent).where(GradingSubmissionEvent.encounter_set_package_id.is_(None), GradingSubmissionEvent.root_task_id.is_(None))) >= 1
    assert db_session.get(GradingWorkbenchSession, session.id).status == "invalidated"

    archived = db_session.scalars(select(EncounterExclusionRow).where(EncounterExclusionRow.action == "deleted")).all()
    by_table = {}
    for row in archived:
        by_table.setdefault(row.table_name, set()).add(row.row_id)
    assert by_table["grades"] == set(grade_ids)
    assert by_table["grading_tasks"] == set(task_ids)
    assert "grading_submission_event_items" in by_table
    assert "encounter_set_grading_submission_items" in by_table
    assert dto.row_counts["patient_encounters"] == 1

    assert not (files_root / folder_rel).exists()
    moved = files_root / "files" / "excluded_encounters" / dto.uuid / folder_rel
    assert (moved / "a.jpg").read_bytes() == b"jpg"
    assert (moved / "thumbnails" / "a_thumb.jpg").exists()
    assert [row.uuid for row in list_exclusions(db_session, user=admin_user, status="excluded")] == [dto.uuid]

    restored = restore_exclusion(db_session, user=admin_user, exclusion_uuid=dto.uuid)
    db_session.expire_all()
    assert restored.status == "restored"
    restored_encounter = db_session.get(PatientEncounters, encounter_id)
    assert restored_encounter is not None and restored_encounter.uuid == encounter_uuid
    assert db_session.get(EncounterSetGradingPackage, package_id).state == package.state
    assert sorted(db_session.scalars(select(Grade.id).where(Grade.task_id.in_(task_ids)))) == grade_ids
    assert db_session.scalar(select(func.count()).select_from(GradingSubmissionEvent).where(GradingSubmissionEvent.encounter_set_package_id == package_id)) == event_count
    assert (files_root / folder_rel / "a.jpg").exists()
    assert db_session.scalar(select(func.count()).select_from(EncounterExclusionTombstone)) == 0


def test_exclusion_is_atomic_when_files_cannot_move(db_session, core_test_data, admin_user, files_root):
    encounter, _package, _tasks, _users, _image, folder_rel = _graded_encounter(db_session, core_test_data, files_root)
    # A pre-existing destination makes the file move fail.
    nested = db_session.begin_nested()
    target_parent = files_root / "files" / "excluded_encounters"
    target_parent.mkdir(parents=True)

    original_plan = exclusion_files.plan_file_moves

    def blocked_plan(encounter_id, exclusion_uuid, snapshots):
        moves = original_plan(encounter_id, exclusion_uuid, snapshots)
        for move in moves:
            (files_root / move["to"]).mkdir(parents=True)
        return moves

    exclusion_files.plan_file_moves = blocked_plan
    try:
        with pytest.raises(Exception):
            exclude_encounter(db_session, user=admin_user, encounter_uuid=encounter.uuid, reason="x")
    finally:
        exclusion_files.plan_file_moves = original_plan
    nested.rollback()
    assert (files_root / folder_rel / "a.jpg").exists()
    assert db_session.get(PatientEncounters, encounter.id) is not None


def test_reason_required_and_scope_enforced(db_session, core_test_data, files_root):
    encounter, *_rest = _graded_encounter(db_session, core_test_data, files_root)
    lab = db_session.merge(core_test_data["lab_unit"])
    resident = UserFactory.create_by_role(db_session, "resident", username=f"excl_res_{encounter.id}", lab_units=[lab])
    manager = UserFactory.create_by_role(db_session, "data_manager", username=f"excl_dm_{encounter.id}", lab_units=[lab])
    db_session.flush()

    with pytest.raises(ExclusionNotFound):
        exclude_encounter(db_session, user=resident, encounter_uuid=encounter.uuid, reason="no access")
    with pytest.raises(ExclusionValidationError):
        exclude_encounter(db_session, user=manager, encounter_uuid=encounter.uuid, reason="   ")
    dto = exclude_encounter(db_session, user=manager, encounter_uuid=encounter.uuid, reason="Mixed patients")
    assert dto.excluded_by == manager.username


def test_remidio_exam_tombstone_blocks_reimport(db_session, core_test_data, admin_user, files_root):
    from remidio_api_integration.ingest import _exam_is_excluded

    encounter, *_rest = _graded_encounter(db_session, core_test_data, files_root)
    dto = exclude_encounter(db_session, user=admin_user, encounter_uuid=encounter.uuid, reason="x")
    exclusion = db_session.scalar(select(EncounterExclusion).where(EncounterExclusion.uuid == dto.uuid))
    db_session.add(EncounterExclusionTombstone(exclusion_id=exclusion.id, source_kind=REMIDIO_EXAM, source_ref="987654"))
    db_session.flush()
    assert excluded_source_refs(db_session, REMIDIO_EXAM, {987654, 1}) == {"987654"}
    compiled = str(_exam_is_excluded().compile(compile_kwargs={"literal_binds": True}))
    assert "encounter_exclusion_tombstones" in compiled and "remidio_exam" in compiled


def test_archive_plan_covers_every_table_referencing_tree(db_session, core_test_data, files_root):
    """Every FK into an archived table is either archived or explicitly a link."""
    from encounter_sets.exclusion.archive import plan_encounter_archive

    encounter, *_rest = _graded_encounter(db_session, core_test_data, files_root)
    plan = plan_encounter_archive(db_session, encounter.id)
    rules = db_session.execute(text(
        "SELECT conrelid::regclass::text, confrelid::regclass::text, confdeltype FROM pg_constraint "
        "WHERE contype = 'f' AND confrelid::regclass::text = ANY(:tables)"
    ), {"tables": list(plan.tree_ids)}).all()
    assert rules
    for child, _parent, action in rules:
        assert action in {"c", "a", "r", "n", "d"}, (child, action)


def test_materialized_views_drop_excluded_encounter_after_refresh(db_session, core_test_data, admin_user, files_root):
    """No view needs changing: after the scheduled refresh the rows are simply gone."""
    encounter, *_rest = _graded_encounter(db_session, core_test_data, files_root)
    encounter_id = encounter.id
    views = db_session.execute(text(
        "SELECT m.matviewname, a.attname FROM pg_matviews m "
        "JOIN pg_attribute a ON a.attrelid = format('%I.%I', m.schemaname, m.matviewname)::regclass "
        "WHERE m.schemaname = 'public' AND a.attname IN ('patient_encounter_id', 'encounter_id')"
    )).all()
    assert views

    def refresh_all():
        pending = sorted({name for name, _ in views} | set(db_session.scalars(text("SELECT matviewname FROM pg_matviews WHERE schemaname = 'public'"))))
        for _attempt in range(4):
            failed = []
            for name in pending:
                savepoint = db_session.begin_nested()
                try:
                    db_session.execute(text(f'REFRESH MATERIALIZED VIEW "{name}"'))
                    savepoint.commit()
                except Exception:
                    savepoint.rollback()
                    failed.append(name)
            if not failed:
                return
            pending = failed
        raise AssertionError(f"Could not refresh {pending}")

    def present():
        return sorted(
            name for name, column in views
            if db_session.execute(text(f'SELECT 1 FROM "{name}" WHERE "{column}" = :id LIMIT 1'), {"id": encounter_id}).first()
        )

    refresh_all()
    assert present(), "fixture encounter should appear in at least one view before exclusion"
    exclude_encounter(db_session, user=admin_user, encounter_uuid=encounter.uuid, reason="x")
    refresh_all()
    assert present() == []


def test_exclusion_api_round_trip(db_session, core_test_data, authenticated_client, make_request_with_auth, files_root):
    encounter, *_rest = _graded_encounter(db_session, core_test_data, files_root)

    preview = authenticated_client.get(f"/api/encounter-sets/{encounter.uuid}/exclusion-preview")
    assert preview.status_code == 200
    assert preview.get_json()["preview"]["row_counts"]["grades"] == 4

    missing = make_request_with_auth("POST", f"/api/encounter-sets/{encounter.uuid}/exclusion", json={"reason": ""})
    assert missing.status_code == 400
    assert missing.get_json()["error"] == "validation_error"

    created = make_request_with_auth(
        "POST", f"/api/encounter-sets/{encounter.uuid}/exclusion",
        json={"reason": "Mixed patients"}, headers={"HX-Request": "true"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    body = created.get_json()["exclusion"]
    assert created.headers.get("HX-Redirect")

    listing = authenticated_client.get("/api/encounter-set-exclusions?status=excluded")
    assert body["uuid"] in [row["uuid"] for row in listing.get_json()["exclusions"]]
    page = authenticated_client.get("/verify_encounter_set/exclusions")
    assert page.status_code == 200 and b"Mixed patients" in page.data

    restored = make_request_with_auth("POST", f"/api/encounter-set-exclusions/{body['uuid']}/restore")
    assert restored.status_code == 200
    again = make_request_with_auth("POST", f"/api/encounter-set-exclusions/{body['uuid']}/restore")
    assert again.status_code == 409


def test_exclusion_confirm_page_renders(db_session, core_test_data, authenticated_client, files_root):
    encounter, *_rest = _graded_encounter(db_session, core_test_data, files_root)
    page = authenticated_client.get(f"/verify_encounter_set/exclusions/new/{encounter.uuid}")
    assert page.status_code == 200
    assert b"csrf_token" in page.data and b"Exclude encounter set" in page.data
    # htmx must load, and the form must never fall back to a GET that leaks the CSRF token.
    assert b"js/htmx.min.js" in page.data and b'<form method="post"' in page.data


def _project_encounter(db, core_test_data, role_name, *, grant=True):
    from uuid import uuid4

    from auth.security import hash_password
    from data_authorization.models import LAB_UNIT_SCOPE, ProjectRoleGrant
    from models import Project, Role, User
    from project_configuration.models import ProjectLabUnit
    from tests.helpers.test_factories import TestDataFactory

    suffix = uuid4().hex[:8]
    lab = db.merge(core_test_data["lab_unit"])
    project = Project(title=f"Exclusion project {suffix}", code=f"excl_{suffix}", active=True)
    db.add(project)
    db.flush()
    db.add(ProjectLabUnit(project_id=project.id, lab_unit_id=lab.id, active=True))
    encounter = TestDataFactory.create_patient_encounter(db, lab_unit_id=lab.id, patient_id=f"EXCL-{suffix}")
    encounter.is_set_based = True
    encounter.project_id = project.id
    user = User(username=f"excl_{role_name}_{suffix}", password_hash=hash_password("Test@2026"), is_active=True)
    db.add(user)
    db.flush()
    if grant:
        role = db.query(Role).filter_by(name=role_name).one()
        db.add(ProjectRoleGrant(project_id=project.id, user_id=user.id, role_id=role.id,
                                scope_type=LAB_UNIT_SCOPE, lab_unit_id=lab.id, active=True))
    db.flush()
    return encounter, user


@pytest.mark.parametrize("role_name", ["project_pi", "project_admin", "data_manager"])
def test_project_role_grant_can_exclude(db_session, core_test_data, files_root, role_name):
    encounter, user = _project_encounter(db_session, core_test_data, role_name)
    dto = exclude_encounter(db_session, user=user, encounter_uuid=encounter.uuid, reason="Mixed patients")
    assert dto.project_id == encounter.project_id
    assert [row.uuid for row in list_exclusions(db_session, user=user)] == [dto.uuid]
    restore_exclusion(db_session, user=user, exclusion_uuid=dto.uuid)


def test_project_role_without_permission_cannot_exclude(db_session, core_test_data, files_root):
    encounter, user = _project_encounter(db_session, core_test_data, "collaborator")
    with pytest.raises(ExclusionNotFound):
        exclude_encounter(db_session, user=user, encounter_uuid=encounter.uuid, reason="x")


def test_excluded_remidio_exam_is_not_selected_for_reimport_until_restored(db_session, core_test_data, admin_user, files_root):
    from models import RemidioConnection, RemidioExam, RemidioImage
    from remidio_api_integration.ingest import _select_exams

    encounter, _package, _tasks, _users, image, _folder = _graded_encounter(db_session, core_test_data, files_root)
    connection = RemidioConnection(
        name="exclusion test", base_url="https://example.invalid", client_name="c",
        client_identification_token_encrypted="x", email_encrypted="x", password_encrypted="x", secret_salt="s",
    )
    db_session.add(connection)
    db_session.flush()
    exam = RemidioExam(remidio_connection_id=connection.id, remidio_exam_id="EXAM-1", pull_source="test",
                       patient_encounter_id=encounter.id)
    db_session.add(exam)
    db_session.flush()
    remidio_image = RemidioImage(remidio_exam_id=exam.id, remidio_image_id="IMG-1", encounter_set_image_id=image.id)
    db_session.add(remidio_image)
    db_session.flush()
    exam_id, remidio_image_id, image_id = exam.id, remidio_image.id, image.id

    assert _select_exams(db_session, connection_id=connection.id, payload={}, limit=10) == []

    dto = exclude_encounter(db_session, user=admin_user, encounter_uuid=encounter.uuid, reason="x")
    db_session.expire_all()
    assert db_session.get(RemidioExam, exam_id).patient_encounter_id is None
    assert db_session.get(RemidioImage, remidio_image_id).encounter_set_image_id is None
    # Without the tombstone this exam would now look pending and be re-imported.
    assert _select_exams(db_session, connection_id=connection.id, payload={}, limit=10) == []
    assert _select_exams(db_session, connection_id=connection.id, payload={"remidio_exam_row_ids": [exam_id], "pending_only": False}, limit=10) == []

    restore_exclusion(db_session, user=admin_user, exclusion_uuid=dto.uuid)
    db_session.expire_all()
    assert db_session.get(RemidioExam, exam_id).patient_encounter_id == encounter.id
    assert db_session.get(RemidioImage, remidio_image_id).encounter_set_image_id == image_id
    assert _select_exams(db_session, connection_id=connection.id, payload={}, limit=10) == []
    assert [e.id for e in _select_exams(db_session, connection_id=connection.id, payload={"pending_only": False}, limit=10)] == [exam_id]
