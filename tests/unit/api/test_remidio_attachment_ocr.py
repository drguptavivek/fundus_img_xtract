from api.remidio_api_integration import _attachment_ocr_payload
from encounter_sets.models import EncounterSetAttachment


def test_attachment_ocr_status_payload_includes_amd_report():
    attachment = EncounterSetAttachment(
        patient_encounter_id=1,
        asset_kind="pdf",
        original_filename="aiReport.pdf",
        stored_filename="aiReport.pdf",
        folder_rel="files/test",
        metadata_json={
            "ocr": {
                "status": "completed",
                "amd_report": {
                    "detected": True,
                    "page": 1,
                    "amd_data": {"result": "Signs of AMD detected."},
                },
            }
        },
    )

    payload = _attachment_ocr_payload(attachment, queued=False)

    assert payload["status"] == "completed"
    assert payload["amd_report"]["page"] == 1
    assert payload["amd_report"]["amd_data"]["result"] == "Signs of AMD detected."


def test_completed_ocr_with_missing_referral_remains_pending():
    from api.remidio_api_integration import _project_ocr_counts
    from models import PatientEncounters
    from remidio_api_integration.service import _attachment_ocr_is_remaining

    attachment = EncounterSetAttachment(
        patient_encounter=PatientEncounters(is_set_based=True, referral_suggestion="missing"),
        asset_kind="pdf", original_filename="report.pdf",
        metadata_json={"remidio_report_id": 12, "remidio_report_type": "aiReport", "ocr": {"status": "completed"}},
    )
    assert _project_ocr_counts([attachment])["pending_count"] == 1
    assert _attachment_ocr_is_remaining(attachment)
    attachment.patient_encounter.referral_suggestion = "no"
    assert _project_ocr_counts([attachment])["done_count"] == 1
    assert not _attachment_ocr_is_remaining(attachment)
    attachment.patient_encounter.referral_suggestion = "missing"
    attachment.patient_encounter.encounter_verified_status = "verified"
    assert _project_ocr_counts([attachment])["done_count"] == 1
    attachment.patient_encounter.encounter_verified_status = None
    attachment.metadata_json = {**attachment.metadata_json, "ocr": {"status": "processing"}}
    counts = _project_ocr_counts([attachment])
    assert counts["processing_count"] == 1
    assert counts["pending_count"] == 0
