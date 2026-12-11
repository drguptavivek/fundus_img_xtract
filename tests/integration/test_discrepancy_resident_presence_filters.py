"""Discrepancy review "Has Resident grade" / "Has Resident2 grade" filters."""
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import text

from models import DiseaseGrading, Grade, GradingTask, PatientEncounters
from regrade.dtos import CreateRegradeTasksInput
from regrade.errors import RegradeError
from tests.helpers.factories import UserFactory
from utils import discrepancy_filters, review_navigation

# Stand-in for the disease MV: the presence filters read the live grades table,
# so the MV row only needs the columns the base/authorization clauses use.
_FAKE_MV = (
    "(SELECT id AS task_id, disease_id, lab_unit_id AS task_lab_unit_id "
    "FROM grading_tasks)"
)


def _authenticate(client, user):
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True


@pytest.fixture
def graded_tasks(db_session, core_test_data):
    """Four tasks: none, resident only, resident2 only, both."""
    lab = db_session.merge(core_test_data["lab_unit"])
    disease = db_session.merge(core_test_data["dr"])
    grading = db_session.query(DiseaseGrading).filter_by(disease_id=disease.id).first()
    admin = UserFactory.create_admin(db_session, username=f"presence_admin_{uuid4().hex[:6]}")
    suffix = uuid4().hex[:6]
    encounters = [
        PatientEncounters(
            name=f"Presence {index}",
            patient_id=f"PRESENCE-{suffix}-{index}",
            capture_date="2026-12-11",
            capture_date_dt=date(2026, 12, 11),
            lab_unit_id=lab.id,
            is_set_based=True,
        )
        for index in range(4)
    ]
    db_session.add_all(encounters)
    db_session.flush()
    tasks = [
        GradingTask(
            patient_encounter_id=encounter.id,
            disease_id=disease.id,
            lab_unit_id=lab.id,
            state="final",
        )
        for encounter in encounters
    ]
    db_session.add_all(tasks)
    db_session.flush()
    slots = {1: ["resident"], 2: ["resident2"], 3: ["resident", "resident2"]}
    for index, roles in slots.items():
        for role in roles:
            db_session.add(
                Grade(
                    task_id=tasks[index].id,
                    grader_user_id=admin.id,
                    role_slot=role,
                    disease_grading_id=grading.id,
                )
            )
    # An arbitrator grade must not count as a Resident grade.
    db_session.add(
        Grade(
            task_id=tasks[0].id,
            grader_user_id=admin.id,
            role_slot="arbitrator",
            disease_grading_id=grading.id,
        )
    )
    db_session.flush()
    return {"tasks": tasks, "admin": admin, "lab": lab, "disease": disease}


def _matching_task_ids(db_session, graded_tasks, monkeypatch, **presence):
    monkeypatch.setattr(
        discrepancy_filters, "get_mv_name_for_disease", lambda db, disease_id: _FAKE_MV
    )
    task_ids = [task.id for task in graded_tasks["tasks"]]
    mv_name, where_sql, params, _ = discrepancy_filters.build_discrepancy_filter_query(
        db_session,
        {
            "disease_id": graded_tasks["disease"].id,
            "allowed_lab_units": [graded_tasks["lab"].id],
            "project_capability_user_id": graded_tasks["admin"].id,
            "allow_classical_capability": True,
            "task_ids": task_ids,
            **presence,
        },
    )
    rows = db_session.execute(
        text(f"SELECT v.task_id FROM {mv_name} v WHERE {where_sql}"), params
    ).fetchall()
    return {task_ids.index(row.task_id) for row in rows}


@pytest.mark.parametrize(
    "presence,expected",
    [
        ({}, {0, 1, 2, 3}),
        ({"has_resident": "yes"}, {1, 3}),
        ({"has_resident": "no"}, {0, 2}),
        ({"has_resident2": "yes"}, {2, 3}),
        ({"has_resident2": "no"}, {0, 1}),
        ({"has_resident": "yes", "has_resident2": "no"}, {1}),
        ({"has_resident": "no", "has_resident2": "no"}, {0}),
        ({"has_resident": "bogus", "has_resident2": ""}, {0, 1, 2, 3}),
    ],
)
def test_presence_filters_select_tasks_by_saved_role_grade(
    presence, expected, db_session, graded_tasks, monkeypatch
):
    assert _matching_task_ids(db_session, graded_tasks, monkeypatch, **presence) == expected


def test_presence_filter_values_are_bound_parameters(monkeypatch):
    monkeypatch.setattr(
        discrepancy_filters, "get_mv_name_for_disease", lambda db, disease_id: "mv_test"
    )

    class _NoGradesDB:
        def query(self, *args, **kwargs):
            return self

        def filter(self, *args, **kwargs):
            return self

        def all(self):
            return []

    _, where_sql, params, _ = discrepancy_filters.build_discrepancy_filter_query(
        _NoGradesDB(),
        {
            "disease_id": 1,
            "allowed_lab_units": [1],
            "project_capability_user_id": 1,
            "has_resident": "yes",
            "has_resident2": "no",
        },
    )
    assert params["has_resident_role_slot"] == "resident"
    assert params["has_resident2_role_slot"] == "resident2"
    assert "'resident'" not in where_sql
    assert "NOT EXISTS" in where_sql


def test_page_renders_and_propagates_presence_filters(
    client, db_session, graded_tasks
):
    # The disease picker is derived from existing tasks in the reviewer's lab.
    lab = graded_tasks["lab"]
    disease = graded_tasks["disease"]
    reviewer = UserFactory.create_by_role(
        db_session,
        "discrepancy_reviewer",
        username=f"presence_reviewer_{uuid4().hex[:6]}",
        lab_units=[lab],
    )
    _authenticate(client, reviewer)
    url = (
        f"/review/discrepancy-review?disease_id={disease.id}"
        "&has_resident=yes&has_resident2=no"
    )
    for headers in ({}, {"HX-Request": "true"}):
        response = client.get(url, headers=headers)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        # Export form carries the active filters (and its CSRF token).
        assert 'name="has_resident" value="yes"' in html
        assert 'name="has_resident2" value="no"' in html
        assert 'name="csrf_token"' in html
        if not headers:
            assert 'id="hasResidentSelect"' in html
            assert '<option value="yes" selected>Has Resident</option>' in html
            assert '<option value="no" selected>No Resident2</option>' in html


def test_save_next_navigation_passes_presence_filters(monkeypatch):
    captured = {}

    def fake_build(_db, filters):
        captured.update(filters)
        return "", "", {}, None

    monkeypatch.setattr(review_navigation, "build_discrepancy_filter_query", fake_build)
    review_navigation.get_next_review_tasks(
        object(),
        current_task_id=5,
        disease_id=1,
        lab_unit_ids=[1],
        has_resident="no",
        has_resident2="yes",
    )
    assert captured["has_resident"] == "no"
    assert captured["has_resident2"] == "yes"


def _regrade_payload(**filters):
    return {
        "disease_id": 1,
        "assigned_to_user_id": 2,
        "notes": "Recheck",
        "filters": filters,
    }


def test_regrade_api_payload_accepts_presence_filters():
    command = CreateRegradeTasksInput.from_payload(
        _regrade_payload(has_resident="yes", has_resident2="no")
    )
    assert command.filters["has_resident"] == "yes"
    assert command.filters["has_resident2"] == "no"


@pytest.mark.parametrize("name", ["has_resident", "has_resident2"])
def test_regrade_api_payload_rejects_invalid_presence_value(name):
    with pytest.raises(RegradeError):
        CreateRegradeTasksInput.from_payload(_regrade_payload(**{name: "maybe"}))
