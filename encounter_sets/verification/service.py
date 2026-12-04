"""Atomic verification rules shared by HTTP requests and background jobs."""
from __future__ import annotations

from dataclasses import dataclass

from auth.utils import utcnow
from encounter_sets.permissions import apply_classical_or_project_permission_scope
from models import EncounterSetImage, PatientEncounters, EncounterSetGradingPackage
from encounter_sets.models import EncounterSetAttachment
from services.encounter_referral_suggestion import derive_referral_positive_diseases_from_attachment_metadata, normalize_referral_suggestion, update_encounter_referral_suggestion_from_attachments
from services.encounter_set_ai_inference import create_wadhwani_task_ids_for_encounter
from services.project_referral_diseases import canonicalize_project_positive_diseases, list_project_positive_disease_options
from upload_profiles.image_task_routing import missing_image_task_routing_fields, required_image_task_routing_fields
from .task_service import _active_encounter_set_type_config, _create_verified_encounter_set_tasks
from .sampling import SamplingResult, summaries

VERIFY_ROLES = frozenset({"verifier", "local_admin", "data_manager", "project_pi", "fileUploader", "optometrist", "field_optometrist", "field_ophthalmologist"})


class VerificationError(ValueError):
    def __init__(self, message: str, *, status: int = 409, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.details = details or {}


@dataclass(frozen=True)
class VerificationResult:
    encounter_id: int
    encounter_uuid: str
    state: str
    created_tasks: int = 0
    wadhwani_task_ids: tuple[int, ...] = ()
    sampling: tuple[SamplingResult, ...] = ()


def scoped_encounters(db, user):
    return apply_classical_or_project_permission_scope(
        db.query(PatientEncounters), PatientEncounters, user, VERIFY_ROLES, classical_operation="upload"
    )


def finalize(db, *, user, encounter_uuid: str, review_all: bool = False, suppress_inference: bool = False) -> VerificationResult:
    """Caller owns the transaction; any error rolls back image reviews and tasks."""
    if not user or not user.is_active:
        raise VerificationError("Verification permission is no longer available.", status=403)
    encounter = scoped_encounters(db, user).filter_by(uuid=encounter_uuid, is_set_based=True).with_for_update().first()
    if encounter is None:
        raise VerificationError("EncounterSet not found or outside your verification scope.", status=404)
    if encounter.encounter_verified_status in {"verified", "excluded"}:
        return VerificationResult(encounter.id, encounter.uuid, "skipped")
    images = db.query(EncounterSetImage).filter_by(patient_encounter_id=encounter.id).with_for_update().all()
    config = _active_encounter_set_type_config(encounter)
    violations = [
        {"image_uuid": image.uuid, "spatial_position": image.spatial_position, "missing_fields": [field.key for field in missing]}
        for image in images if (missing := missing_image_task_routing_fields(image, config))
    ]
    if violations:
        keys = {key for row in violations for key in row["missing_fields"]}
        fields = [field for field in required_image_task_routing_fields(config) if field.key in keys]
        raise VerificationError(
            f"Cannot finalize: {len(violations)} applicable image(s) are missing required task-routing metadata: {', '.join(field.label for field in fields)}. Complete image metadata before verification.",
            details={"missing_fields": [field.key for field in fields], "images": violations},
        )
    if review_all:
        for image in images:
            image.is_reviewed = True
    unreviewed = sum(not image.is_reviewed for image in images)
    if unreviewed:
        raise VerificationError(f"Cannot finalize: {unreviewed} image(s) not yet reviewed. Please review all images before verifying.")
    if normalize_referral_suggestion(encounter.referral_suggestion) == "missing":
        update_encounter_referral_suggestion_from_attachments(db, encounter.id, preserve_existing_when_missing=True)
    if normalize_referral_suggestion(encounter.referral_suggestion) == "missing":
        raise VerificationError("Cannot finalize: Referral Yes/No is missing. Run pending report OCR, wait for completion, then retry verification; if no report result is available, set Referral on the Verify page.")
    if encounter.referral_suggestion == "yes":
        values = list(encounter.referral_positive_diseases_json or [])
        if not values:
            attachments = db.query(EncounterSetAttachment.metadata_json).filter_by(patient_encounter_id=encounter.id).all()
            inferred = derive_referral_positive_diseases_from_attachment_metadata(metadata for (metadata,) in attachments)
            supported, _unsupported = canonicalize_project_positive_diseases(db, project_id=encounter.project_id, values=inferred)
            values = list(supported)
        if not values:
            options = list_project_positive_disease_options(db, project_id=encounter.project_id)
            if len(options) == 1:
                values = [options[0].name]
        diseases, invalid = canonicalize_project_positive_diseases(db, project_id=encounter.project_id, values=values)
        if invalid or not diseases:
            raise VerificationError("Cannot finalize: select at least one positive disease from this project's grading or referral disease options for a referral-positive EncounterSet.")
        encounter.referral_positive_diseases_json = list(diseases)
    elif encounter.referral_suggestion == "no":
        encounter.referral_positive_diseases_json = []
    reopened = bool((encounter.metadata_json or {}).get("verification", {}).get("reopened"))
    if reopened:
        from .reopen_service import snapshot_encounter
        before = snapshot_encounter(db, encounter)
    encounter.encounter_verified_status = "verified"
    encounter.encounter_verified_by = user.username
    encounter.encounter_verified_at = utcnow()
    if reopened:
        from .models import EncounterVerificationHistory
        metadata = dict(encounter.metadata_json or {})
        metadata["verification"] = {**(metadata.get("verification") or {}), "reopened": False}
        encounter.metadata_json = metadata
        db.flush()
        db.add(EncounterVerificationHistory(patient_encounter_id=encounter.id, action_type="reverified", actor_user_id=user.id, before_json=before, after_json=snapshot_encounter(db, encounter)))
    created_tasks = _create_verified_encounter_set_tasks(db, encounter)
    inference_ids = () if suppress_inference else tuple(create_wadhwani_task_ids_for_encounter(db, encounter, trigger_timing="after_verification"))
    packages = db.query(EncounterSetGradingPackage).filter_by(patient_encounter_id=encounter.id).all()
    return VerificationResult(encounter.id, encounter.uuid, "verified", created_tasks, inference_ids, summaries(packages))
