"""Screening cards share automated result rules across ZIP and EncounterSet images."""
import pytest
from sqlalchemy import select

from models import DiabeticRetinopathyReport, DiseaseGrading, EncounterSetImage, Grade, GradingTask
from screenings.presentation import summaries
from tests.integration.test_legacy_zip_wai import legacy  # noqa: F401


@pytest.mark.parametrize("set_based", [False, True])
def test_screening_summary_shows_reports_ai_grades_and_stored_demographics(legacy, core_test_data, auth_client_factory, set_based):
    db = legacy.db
    encounter = legacy.encounter
    encounter.metadata_json = {"patient": {"patient_age_yrs": 0, "sex": "female"}}
    disease = core_test_data["glaucoma"]
    impression = db.scalar(select(DiseaseGrading).where(DiseaseGrading.disease_id == disease.id, DiseaseGrading.impression == "Glaucoma"))
    assert impression is not None
    if set_based:
        image = EncounterSetImage(patient_encounter_id=encounter.id, spatial_position=1, original_filename="status.jpg", folder_rel="files/test")
        db.add(image)
        db.flush()
        task = GradingTask(encounter_set_image_id=image.id, disease_id=disease.id, lab_unit_id=encounter.lab_unit_id)
    else:
        task = GradingTask(encounter_file_id=legacy.image.id, disease_id=disease.id, lab_unit_id=encounter.lab_unit_id)
    db.add(task)
    db.flush()
    db.add(DiabeticRetinopathyReport(patient_encounter_id=encounter.id, result="Signs of DR detected. Examples of lesions are highlighted."))
    db.add(Grade(task_id=task.id, grader_user_id=legacy.user.id, role_slot="resident", disease_grading_id=impression.id))
    db.flush()
    # Expire report collections after inserting rows by foreign key.
    db.expire(encounter, ["dr_reports"])
    before = summaries(db, [encounter])[encounter.id]
    assert before.referral == "yes"
    assert before.wai_pills == []  # Human grades and Remidio OCR are not WAI inference.
    db.add(Grade(task_id=task.id, grader_user_id=legacy.user.id, role_slot="ai", ai_model_id=legacy.dr.ai_model_id, disease_grading_id=impression.id))
    db.flush()
    summary = summaries(db, [encounter])[encounter.id]
    assert summary.age == 0 and summary.sex == "female"
    assert summary.wai_pills[0]["label"] == "RPC-Glau+"
    assert summary.wai_pills[0]["grade"] == "Refer"
    response = auth_client_factory(legacy.user).get("/screenings/?project_id=all&q=OLD-001")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Remidio Refer" in html and "RPC-Glau+ · Refer" in html
    assert "Age: 0" in html and "Sex: female" in html


def test_screening_demographics_do_not_invent_defaults(legacy):
    legacy.encounter.metadata_json = {}
    summary = summaries(legacy.db, [legacy.encounter])[legacy.encounter.id]
    assert summary.age is None and summary.sex is None
    assert summary.wai_pills == [] and summary.referral == "missing"
