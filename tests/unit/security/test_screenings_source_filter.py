"""Source filters narrow the existing screenings authorization boundary."""
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from bs4 import BeautifulSoup

from models import Project
from tests.helpers.test_factories import TestDataFactory
from tests.helpers.factories import UserFactory


def test_admin_screenings_default_zip_and_project_filter(auth_client, hospital_data, db_session, app):
    unit = hospital_data["hospital_a"]["lab_units"][0]
    project = Project(title="Screenings source project", code="SCREEN_SOURCE", active=True)
    db_session.add(project)
    db_session.flush()
    rows = []
    for suffix in ("ZIP1", "ZIP2", "PROJECT", "OTHER"):
        row = TestDataFactory.create_patient_encounter(db_session, lab_unit_id=unit.id, patient_id="SRCFILTER_" + suffix)
        if suffix in {"PROJECT", "OTHER"}:
            row.zip_file_id = None
            row.is_set_based = True
        if suffix == "PROJECT":
            row.project_id = project.id
        rows.append(row)
    db_session.flush()
    client = auth_client(UserFactory.create_admin(db_session, username="screen_source_admin"))
    default = client.get("/screenings/?q=SRCFILTER_")
    assert default.status_code == 200
    assert b"SRCFILTER_ZIP1" in default.data and b"SRCFILTER_ZIP2" in default.data
    assert b"SRCFILTER_PROJECT" not in default.data and b"SRCFILTER_OTHER" not in default.data
    selected = client.get(f"/screenings/?project_id={project.id}&q=SRCFILTER_")
    assert selected.status_code == 200
    assert b"SRCFILTER_PROJECT" in selected.data
    assert b"SRCFILTER_ZIP1" not in selected.data and b"SRCFILTER_OTHER" not in selected.data
    assert b"Screenings source project" in selected.data
    all_rows = client.get("/screenings/?project_id=all&q=SRCFILTER_")
    assert all(row.patient_id.encode() in all_rows.data for row in rows)
    detail = client.get(f"/screenings/{rows[2].id}?project_id={project.id}")
    assert detail.status_code == 200
    assert f"project_id={project.id}".encode() in detail.data
    with patch.dict(app.config, {"SCREENINGS_PAGE_SIZE": 1}):
        page = client.get("/screenings/?project_id=legacy_zip&q=SRCFILTER_")
    soup = BeautifulSoup(page.data, "html.parser")
    next_link = next(a for a in soup.find_all("a", href=True) if a.get_text(strip=True) == "Next →")
    assert parse_qs(urlsplit(next_link["href"]).query)["project_id"] == ["legacy_zip"]
    assert client.get("/screenings/?project_id=not-a-project").status_code == 400


def test_project_filter_does_not_expand_classical_access(auth_client, hospital_data, hosp_a_data_manager, db_session):
    project = Project(title="Restricted source project", code="RESTRICT_SOURCE", active=True)
    db_session.add(project)
    db_session.flush()
    row = TestDataFactory.create_patient_encounter(db_session, lab_unit_id=hospital_data["hospital_a"]["lab_units"][0].id, patient_id="SOURCE_MUST_NOT_LEAK")
    row.project_id = project.id
    db_session.flush()
    client = auth_client(db_session.merge(hosp_a_data_manager))
    for source in ("all", str(project.id), "legacy_zip"):
        response = client.get("/screenings/?project_id=" + source)
        assert response.status_code == 200
        assert b"SOURCE_MUST_NOT_LEAK" not in response.data
        assert b"Restricted source project" not in response.data
