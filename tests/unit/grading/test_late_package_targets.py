"""Late targets must never strand a graded EncounterSet package.

Live packages 560/645/646 completed their resident stage, then a re-run of
EncounterSet task creation attached extra image targets to them. Those targets
were never part of the submitted stage, so the package could never complete
and Resident 2 could never open it.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations

from auth.utils import utcnow
from encounter_sets.verification.task_service import _get_or_create_package_task
from grading.workbench.package_workflow import (
    complete_package_submission,
    editable_tasks,
)
from models import EncounterSetImage, GradingTask
from tests.unit.grading.test_workbench_package_recovery import (
    _package_fixture,
    _partial_grade,
    _submit_stage,
)

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "migrations/versions/aac5cf96157b_detach_late_encounter_set_package_targets.py"
)


def _image(db, package):
    image = EncounterSetImage(
        patient_encounter_id=package.patient_encounter_id,
        spatial_position=9,
        original_filename=f"late_{uuid4().hex[:8]}.jpg",
        folder_rel="tests/late_targets",
    )
    db.add(image)
    db.flush()
    return image


def _add_target(db, package, image_task, image):
    return _get_or_create_package_task(
        db,
        package=package,
        encounter=package.patient_encounter,
        disease_id=image_task.disease_id,
        target_level="image",
        source="late_target_test",
        scope=image_task.encounter_set_scope,
        image=image,
    )


def test_ungraded_package_still_accepts_new_targets(db_session, core_test_data):
    package, image_task, _set, _labels, _users = _package_fixture(db_session, core_test_data)

    assert _add_target(db_session, package, image_task, _image(db_session, package)) is True
    assert "skipped_late_targets" not in (package.metadata_json or {})


def test_graded_package_skips_and_records_late_target(db_session, core_test_data):
    package, image_task, _set, labels, users = _package_fixture(db_session, core_test_data)
    _partial_grade(
        db_session, image_task, users["resident"], "resident",
        labels[image_task.disease_id][0], created_at=utcnow(),
    )
    before = {task.id for task in package.tasks}
    image = _image(db_session, package)

    assert _add_target(db_session, package, image_task, image) is False
    # A re-run records the same target once.
    assert _add_target(db_session, package, image_task, image) is False
    db_session.flush()
    db_session.expire_all()

    assert {task.id for task in package.tasks} == before
    skipped = package.metadata_json["skipped_late_targets"]
    assert len(skipped) == 1
    assert skipped[0]["image_id"] == image.id
    assert skipped[0]["target_level"] == "image"


def test_graded_package_does_not_attach_unscoped_member(db_session, core_test_data):
    package, image_task, set_task, labels, users = _package_fixture(
        db_session, core_test_data
    )
    _submit_stage(db_session, package, [image_task, set_task], labels, users["resident"], "resident")
    image = _image(db_session, package)
    member = GradingTask(
        encounter_set_package_id=package.id,
        encounter_set_image_id=image.id,
        disease_id=image_task.disease_id,
        lab_unit_id=image_task.lab_unit_id,
        grading_target_level="image",
        state="pending",
    )
    db_session.add(member)
    db_session.flush()

    assert _add_target(db_session, package, image_task, image) is False
    assert member.encounter_set_scope_id is None


def _run(direction, db):
    spec = importlib.util.spec_from_file_location("late_target_migration", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    context = MigrationContext.configure(db.connection())
    with Operations.context(context):
        getattr(module, direction)()
    db.expire_all()


def test_migration_detaches_late_target_and_downgrade_restores_it(
    db_session, core_test_data
):
    package, image_task, set_task, labels, users = _package_fixture(
        db_session, core_test_data
    )
    _submit_stage(db_session, package, [image_task, set_task], labels, users["resident"], "resident")
    # The live shape: after the stage was submitted, a target was attached.
    late = GradingTask(
        encounter_set_package_id=package.id,
        encounter_set_scope_id=image_task.encounter_set_scope_id,
        encounter_set_image_id=_image(db_session, package).id,
        disease_id=image_task.disease_id,
        lab_unit_id=image_task.lab_unit_id,
        grading_target_level="image",
        state="pending",
    )
    db_session.add(late)
    db_session.flush()
    scope_id = late.encounter_set_scope_id
    db_session.expire_all()
    assert complete_package_submission(package, "resident") is None
    assert editable_tasks(package, "resident2", users["resident2"].id) == []

    _run("upgrade", db_session)
    _run("upgrade", db_session)  # idempotent

    assert late.encounter_set_package_id is None
    assert late.encounter_set_scope_id is None
    recorded = package.metadata_json["detached_late_targets"]
    assert [entry["task_id"] for entry in recorded] == [late.id]
    assert complete_package_submission(package, "resident") is not None
    assert editable_tasks(package, "resident2", users["resident2"].id)
    # Graded targets are never touched.
    assert image_task.encounter_set_package_id == package.id

    _run("downgrade", db_session)

    assert late.encounter_set_package_id == package.id
    assert late.encounter_set_scope_id == scope_id
    assert "detached_late_targets" not in (package.metadata_json or {})
