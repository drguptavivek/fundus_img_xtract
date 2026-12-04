"""Read-only screening card demographics and automated report summaries."""
from dataclasses import dataclass
from typing import Any

from remidio_api_integration.wai_pills import encounter_pills, wai_results_by_encounter
from services.encounter_referral_suggestion import derive_referral_suggestion_from_attachment_metadata, normalize_referral_suggestion


@dataclass(frozen=True)
class ScreeningSummary:
    age: Any
    sex: Any
    referral: str
    wai_pills: list[dict]


def summaries(db, encounters) -> dict[int, ScreeningSummary]:
    ids = [encounter.id for encounter in encounters]
    set_results = wai_results_by_encounter(db, ids)
    zip_results = wai_results_by_encounter(db, ids, legacy_zip=True)
    result = {}
    for encounter in encounters:
        metadata = encounter.metadata_json or {}
        patient = metadata.get("patient") if isinstance(metadata.get("patient"), dict) else {}

        def stored(*keys):
            for source in (patient, metadata):
                for key in keys:
                    value = source.get(key)
                    if value is not None and str(value).strip():
                        return value
            return None

        referral = normalize_referral_suggestion(encounter.referral_suggestion)
        if referral == "missing":
            findings = [attachment.metadata_json or {} for attachment in encounter.encounter_set_attachments]
            for kind, rows in (("dr", encounter.dr_reports), ("amd", encounter.amd_reports), ("glaucoma", encounter.glaucoma_reports)):
                # Each report remains separate so a positive finding is not lost.
                for report in rows:
                    findings.append({"ocr": {kind + "_report": {kind + "_data": {"result": report.result}}}})
            referral = derive_referral_suggestion_from_attachment_metadata(findings)
        images = dict(set_results.get(encounter.id, {}))
        # Distinct key space for legacy files and EncounterSet images.
        images.update({-image_id: values for image_id, values in zip_results.get(encounter.id, {}).items()})
        result[encounter.id] = ScreeningSummary(stored("patient_age_yrs", "age", "age_yrs", "patient_age"), stored("sex", "gender"), referral, encounter_pills(images))
    return result
