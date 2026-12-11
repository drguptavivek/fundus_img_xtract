"""Project export filters on Remidio (API + OCR fallback) and WAI AI results."""

from datetime import date
from zipfile import ZipFile

import pandas as pd
import pytest

from data_authorization.models import ProjectRoleGrant
from models import (
    AIModel,
    AMDReport,
    DiabeticRetinopathyReport,
    DiseaseGrading,
    EncounterSetImage,
    GlaucomaReport,
    Grade,
    GradingTask,
    PatientEncounters,
    Project,
    RemidioConnection,
    RemidioExam,
    RemidioReport,
    Role,
    User,
)
from project_configuration.models import ProjectLabUnit
from project_review.export_service import run_project_export_job
from remote_inference.models import (
    EncounterAIImageResult,
    EncounterAIInferenceRun,
    EncounterAIOutputTarget,
    EncounterAITargetResult,
)

DR_WARN = "Warning: Images insufficient for accurate DR screening"
DR_AMD_WARN = "Warning: Images insufficient for accurate DR and AMD screening"


def _role(db, name):
    role = db.query(Role).filter_by(name=name).one_or_none()
    if role is None:
        role = Role(name=name)
        db.add(role)
        db.flush()
    return role


def _medios(dr, amd, gma, *, dr_input=True, dr_quality=True, amd_quality=True):
    return {
        "suggestedRefer": dr or amd,
        "drResult": {"suggestedRefer": dr, "inputSufficient": dr_input, "qualitySufficient": dr_quality},
        "amdResult": {"suggestedRefer": amd, "inputSufficient": True, "qualitySufficient": amd_quality},
        "gmaResult": {"patientLevelResult": gma, "suggestedRefer": gma != "NO_REFER"},
    }


@pytest.fixture
def seeded(db_session, core_test_data):
    lab = db_session.merge(core_test_data["lab_a1"])
    dr = db_session.merge(core_test_data["dr"])
    dme = db_session.merge(core_test_data["dme"])
    glaucoma = db_session.merge(core_test_data["glaucoma"])
    user = User(username="result_filter_export_manager", password_hash="x", is_active=True)
    project = Project(title="Result Filter Project", code="RESULT_FILTER_PROJECT", active=True)
    connection = RemidioConnection(
        name="c", base_url="https://x", client_name="n", client_identification_token_encrypted="t",
        email_encrypted="e", password_encrypted="p", secret_salt="s",
    )
    wai = AIModel(name="madhunetra_test", version="1")
    db_session.add_all([user, project, connection, wai])
    db_session.flush()
    db_session.add_all([
        ProjectLabUnit(project_id=project.id, lab_unit_id=lab.id, active=True),
        ProjectRoleGrant(
            project_id=project.id, user_id=user.id, role_id=_role(db_session, "data_manager").id,
            scope_type="project", lab_unit_id=None, active=True,
        ),
    ])
    targets = {
        "dr": EncounterAIOutputTarget(ai_model_id=wai.id, target_key="dr", disease_id=dr.id),
        "dme": EncounterAIOutputTarget(ai_model_id=wai.id, target_key="dme", disease_id=dme.id),
    }
    db_session.add_all(targets.values())
    db_session.flush()

    encounters, images = {}, {}
    for key in ("e1", "e2", "e3", "e4", "e5", "e6"):
        encounter = PatientEncounters(
            name="n", patient_id=key, capture_date="2026-09-01", capture_date_dt=date(2026, 9, 1),
            lab_unit_id=lab.id, project_id=project.id, is_set_based=True,
        )
        db_session.add(encounter)
        db_session.flush()
        image = EncounterSetImage(
            patient_encounter_id=encounter.id, spatial_position=1,
            original_filename=f"{key}.jpg", folder_rel="files/result-filter-test",
        )
        db_session.add(image)
        db_session.flush()
        encounters[key], images[key] = encounter, image

    api = {
        "e1": _medios(True, True, "IMMEDIATE_REFER"),
        "e2": _medios(False, True, "SOFT_REFER", dr_input=False, dr_quality=False, amd_quality=False),
        "e6": _medios(False, False, "NO_REFER"),
    }
    for key, raw in api.items():
        exam = RemidioExam(
            remidio_connection_id=connection.id, remidio_exam_id=f"EX-{key}", pull_source="t",
            patient_encounter_id=encounters[key].id,
        )
        db_session.add(exam)
        db_session.flush()
        db_session.add(RemidioReport(
            remidio_exam_id=exam.id, remidio_report_id=f"R-{key}", report_type="mediosAIReport", raw_json=raw,
        ))

    def ocr(key, dr_text, dr_warn, amd_text, amd_warn, gla_text):
        pe = encounters[key].id
        db_session.add_all([
            DiabeticRetinopathyReport(patient_encounter_id=pe, result=dr_text, qualitative_result=dr_warn),
            AMDReport(patient_encounter_id=pe, result=amd_text, qualitative_result=amd_warn),
            GlaucomaReport(patient_encounter_id=pe, result=gla_text),
        ])

    ocr("e3", "Signs of DR detected. Examples of lesions are highlighted. —_— eee axa", DR_WARN,
        "  Signs of AMD detected. Examples of lesions are highlighted.", DR_WARN,
        "Image missing for at least one eye - Referral suggested for further evaluation")
    ocr("e4", "No signs of DR detected.", None,
        "No signs of DR or AMD detected. Re-examine after 12 months", DR_AMD_WARN,
        "Quality Insufficient for at least one eye - Referral suggested for further eva")

    wai_results = {"e1": ("Moderate NPDR", "DME Present"), "e2": ("No DR", "No DME"), "e6": ("Not Gradable", None)}
    for key, (dr_grade, dme_grade) in wai_results.items():
        run = EncounterAIInferenceRun(
            patient_encounter_id=encounters[key].id, ai_model_id=wai.id, request_id=f"req-{key}", status="success",
        )
        db_session.add(run)
        db_session.flush()
        result = EncounterAIImageResult(run_id=run.id, encounter_set_image_id=images[key].id, submitted_eye="right")
        db_session.add(result)
        db_session.flush()
        for target_key, grade in (("dr", dr_grade), ("dme", dme_grade)):
            if grade:
                db_session.add(EncounterAITargetResult(
                    image_result_id=result.id, output_target_id=targets[target_key].id,
                    mapped_grade=grade, derivation_reason="provider",
                ))

    label = db_session.query(DiseaseGrading).filter_by(disease_id=glaucoma.id).first()
    for key, grade_name in (("e2", "Glaucoma"), ("e4", "Normal")):
        task = GradingTask(
            encounter_set_image_id=images[key].id, disease_id=glaucoma.id, lab_unit_id=lab.id,
            grading_target_level="image", state="pending",
        )
        db_session.add(task)
        db_session.flush()
        db_session.add(Grade(task_id=task.id, grader_user_id=user.id, role_slot="ai",
                             disease_grading_id=label.id, grade_name=grade_name))
    db_session.commit()
    return user, project, encounters


EXPECTED = {
    ("remidio_dr", "signs_detected"): {"e1", "e3"},
    ("remidio_dr", "no_signs"): {"e2", "e4", "e6"},
    ("remidio_dr_warning", "missing_images"): {"e2"},
    ("remidio_dr_warning", "poor_quality"): {"e3"},
    ("remidio_dr_warning", "none"): {"e1", "e4", "e6"},
    ("remidio_amd", "refer"): {"e1", "e2", "e3"},
    ("remidio_amd", "dr_or_amd"): {"e1"},
    ("remidio_amd", "amd_only"): {"e2", "e3"},
    ("remidio_amd", "no_signs"): {"e4", "e6"},
    ("remidio_amd_warning", "poor_quality"): {"e2", "e4"},
    ("remidio_amd_warning", "none"): {"e1", "e3", "e6"},
    ("remidio_glaucoma", "refer"): {"e1", "e2", "e3", "e4"},
    ("remidio_glaucoma", "signs_detected"): {"e1", "e2"},
    ("remidio_glaucoma", "immediate"): {"e1"},
    ("remidio_glaucoma", "image_missing"): {"e3"},
    ("remidio_glaucoma", "poor_quality"): {"e4"},
    ("remidio_glaucoma", "no_refer"): {"e6"},
    ("remidio_glaucoma_warning", "missing_images"): {"e3"},
    ("remidio_glaucoma_warning", "poor_quality"): {"e4"},
    ("wai_dr", "referable"): {"e1"},
    ("wai_dr", "any_dr"): {"e1"},
    ("wai_dr", "no_dr"): {"e2"},
    ("wai_dr", "not_gradable"): {"e6"},
    ("wai_dme", "dme_present"): {"e1"},
    ("wai_dme", "no_dme"): {"e2"},
    ("wai_glaucoma", "glaucoma"): {"e2"},
    ("wai_glaucoma", "normal"): {"e4"},
}


def test_preview_counts_each_result_filter(app, seeded):
    user, project, _encounters = seeded
    base = f"/api/projects/{project.id}/exports/preview?grading_filter=all"
    with app.test_client(user=user) as client:
        choices = client.get(f"/api/projects/{project.id}/exports/result-filters")
        assert choices.status_code == 200
        assert {item["key"] for item in choices.get_json()["data"]} >= {
            "remidio_dr", "remidio_amd", "remidio_glaucoma", "wai_dr", "wai_dme", "wai_glaucoma",
        }
        assert client.get(base).get_json()["data"]["encounter_count"] == 6
        for (key, value), expected in EXPECTED.items():
            response = client.get(f"{base}&{key}={value}")
            assert response.status_code == 200, response.get_json()
            assert response.get_json()["data"]["encounter_count"] == len(expected), (key, value)
        combined = client.get(f"{base}&remidio_amd=amd_only&wai_glaucoma=glaucoma")
        assert combined.get_json()["data"]["encounter_count"] == 1
        assert client.get(f"{base}&remidio_dr=bogus").status_code == 400


def test_filtered_image_export_writes_ai_results_manifest(app, db_session, seeded, monkeypatch, tmp_path):
    user, project, encounters = seeded
    queued = []
    monkeypatch.setattr(
        "api.project_review.enqueue_project_export",
        lambda _app, token, payload: queued.append((token, payload)),
    )
    with app.test_client(user=user) as client:
        response = client.post(
            f"/api/projects/{project.id}/exports",
            json={"kind": "images", "grading_filter": "all", "remidio_amd": "refer", "wai_dr": "all"},
        )
    assert response.status_code == 202, response.get_json()
    token, payload = queued[0]
    assert payload["result_filters"] == {"remidio_amd": "refer"}

    monkeypatch.setattr("project_review.export_service.EXPORT_DIR", tmp_path)
    run_project_export_job(token, payload)
    manifest = pd.read_csv(tmp_path / token / "ai_results.csv").set_index("encounter_uuid")
    uuid_to_key = {encounter.uuid: key for key, encounter in encounters.items()}
    assert {uuid_to_key[uuid] for uuid in manifest.index} == {"e1", "e2", "e3"}
    e2 = manifest.loc[encounters["e2"].uuid]
    assert e2["remidio_amd"] == "amd_only"
    assert e2["remidio_amd_label"] == "Refer: signs of AMD detected"
    assert e2["remidio_dr_warning"] == "missing_images"
    assert e2["remidio_glaucoma"] == "disc_suspect"
    assert e2["wai_glaucoma"] == "glaucoma"
    assert manifest.loc[encounters["e3"].uuid]["wai_dr"] == "no_result"
    with ZipFile(tmp_path / token / "1.zip") as archive:
        assert "ai_results.csv" in archive.namelist()
