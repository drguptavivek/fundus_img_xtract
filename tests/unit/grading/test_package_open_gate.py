"""``package_open_for_new_work_clause`` agrees with ``editable_tasks``.

Queue counts and next-work selection use the SQL clause; package acquisition
uses ``editable_tasks``. If they disagree the dashboard offers a package whose
"Initial grading" button fails with "No targets in this package are editable
for the requested slot." Each case below asserts both sides together.
"""

from __future__ import annotations

from datetime import timedelta

from auth.utils import utcnow
from grading.workbench.package_workflow import (
    editable_tasks,
    package_open_for_new_work_clause,
    reconcile_package_state,
)
from models import EncounterSetGradingPackage
from tests.unit.grading.test_workbench_package_recovery import (
    _package_fixture,
    _partial_grade,
    _submit_stage,
)


def _sql_open(db, package, role_slot, user):
    return (
        db.query(EncounterSetGradingPackage.id)
        .filter(
            EncounterSetGradingPackage.id == package.id,
            package_open_for_new_work_clause(
                EncounterSetGradingPackage, role_slot=role_slot, user_id=user.id
            ),
        )
        .first()
        is not None
    )


def _assert_parity(db, package, role_slot, user, expected):
    db.expire_all()
    assert bool(editable_tasks(package, role_slot, user.id)) is expected
    assert _sql_open(db, package, role_slot, user) is expected


def test_fresh_package_is_open_only_to_resident(db_session, core_test_data):
    package, _image, _set, _labels, users = _package_fixture(db_session, core_test_data)

    _assert_parity(db_session, package, "resident", users["resident"], True)
    _assert_parity(db_session, package, "resident2", users["resident2"], False)
    _assert_parity(db_session, package, "arbitrator", users["arbitrator"], False)


def test_partial_grade_by_another_resident_closes_package(db_session, core_test_data):
    package, image_task, _set, labels, users = _package_fixture(db_session, core_test_data)
    _partial_grade(
        db_session,
        image_task,
        users["resident"],
        "resident",
        labels[image_task.disease_id][0],
        created_at=utcnow(),
    )

    _assert_parity(db_session, package, "resident", users["resident"], True)
    _assert_parity(db_session, package, "resident", users["other"], False)


def test_complete_resident_stage_opens_resident2(db_session, core_test_data):
    package, image_task, set_task, labels, users = _package_fixture(
        db_session, core_test_data
    )
    _submit_stage(
        db_session, package, [image_task, set_task], labels, users["resident"], "resident"
    )

    _assert_parity(db_session, package, "resident2", users["resident2"], True)
    _assert_parity(db_session, package, "resident", users["other"], False)
    # The submitter can still revise inside the window through the package
    # endpoint, but the pending queues no longer offer it as new work.
    assert _sql_open(db_session, package, "resident", users["resident"]) is False


def test_resident_submission_past_window_closes_package(db_session, core_test_data):
    """The live package-560 shape: submitted, window closed, target left pending."""
    package, image_task, set_task, labels, users = _package_fixture(
        db_session, core_test_data
    )
    event = _submit_stage(
        db_session, package, [image_task, set_task], labels, users["resident"], "resident"
    )
    event.created_at = utcnow() - timedelta(days=60)
    image_task.state = "pending"
    db_session.flush()

    _assert_parity(db_session, package, "resident", users["resident"], False)


def test_arbitration_scope_opens_arbitrator(db_session, core_test_data):
    package, image_task, set_task, labels, users = _package_fixture(
        db_session, core_test_data
    )
    tasks = [image_task, set_task]
    _submit_stage(db_session, package, tasks, labels, users["resident"], "resident")
    _submit_stage(
        db_session, package, tasks, labels, users["resident2"], "resident2", mismatch=True
    )
    reconcile_package_state(db_session, package, now=utcnow() + timedelta(days=30))
    db_session.flush()

    _assert_parity(db_session, package, "arbitrator", users["arbitrator"], True)


def test_matched_package_is_closed_to_arbitrator(db_session, core_test_data):
    package, image_task, set_task, labels, users = _package_fixture(
        db_session, core_test_data
    )
    tasks = [image_task, set_task]
    _submit_stage(db_session, package, tasks, labels, users["resident"], "resident")
    _submit_stage(db_session, package, tasks, labels, users["resident2"], "resident2")
    reconcile_package_state(db_session, package, now=utcnow() + timedelta(days=30))
    db_session.flush()

    _assert_parity(db_session, package, "arbitrator", users["arbitrator"], False)


def test_resident_submission_missing_a_target_never_opens_resident2(
    db_session, core_test_data
):
    """Live packages 560/645/646: the resident submission skipped image targets."""
    package, image_task, set_task, labels, users = _package_fixture(
        db_session, core_test_data
    )
    event = _submit_stage(
        db_session, package, [image_task, set_task], labels, users["resident"], "resident"
    )
    for item in [item for item in event.items if item.task_id == image_task.id]:
        event.items.remove(item)
    db_session.flush()

    _assert_parity(db_session, package, "resident2", users["resident2"], False)
