import pytest
from PIL import Image
from sqlalchemy import select

from annotation_studies import media
from data_authorization.models import LAB_UNIT_SCOPE, ProjectRoleGrant
from models import EncounterSetImage, PatientEncounters, Project, Role, User
from project_configuration.models import ProjectLabUnit


@pytest.fixture
def source_fixture(db_session, core_test_data, tmp_path, monkeypatch):
    return create_source(db_session, core_test_data, tmp_path, monkeypatch)


def create_source(db, core_test_data, tmp_path, monkeypatch):
    lab = db.merge(core_test_data["lab_a1"])
    other_lab = db.merge(core_test_data["lab_b1"])
    project = Project(title="Study media test", code="STUDY_MEDIA")
    other_project = Project(title="Other media test", code="STUDY_MEDIA_OTHER")
    reader_role = db.scalar(select(Role).where(Role.name == "ophthalmologist"))
    actor = User(username="study_media_reader", password_hash="x", roles=[reader_role], lab_units=[lab])
    db.add_all([project, other_project, actor])
    db.flush()
    mapping = ProjectLabUnit(project_id=project.id, lab_unit_id=lab.id)
    encounter = PatientEncounters(
        project_id=project.id, lab_unit_id=lab.id, is_set_based=True,
        name="Synthetic media", patient_id="STUDY-MEDIA", capture_date="2026-01-01",
    )
    grant = ProjectRoleGrant(
        project_id=project.id, user_id=actor.id, role_id=reader_role.id,
        scope_type=LAB_UNIT_SCOPE, lab_unit_id=lab.id,
    )
    db.add_all([mapping, encounter, grant])
    db.flush()
    row = EncounterSetImage(
        patient_encounter_id=encounter.id, spatial_position=1, original_filename="original.jpg",
        edited_filename="edited.png", folder_rel="files/encounter_sets/synthetic",
        hospital_id=lab.hospital_id, creates_task=False,
    )
    db.add(row)
    db.flush()
    monkeypatch.setattr(media, "BASE_DIR", tmp_path)
    directory = tmp_path / row.folder_rel
    directory.mkdir(parents=True)
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (3, 2), "blue").save(directory / row.original_filename, exif=exif)
    Image.new("RGB", (2, 3), "red").save(directory / row.edited_filename)
    scope = {"actor": actor, "project_id": project.id, "lab_unit_id": lab.id}
    return scope, row, grant, mapping, project, other_project, other_lab, directory
