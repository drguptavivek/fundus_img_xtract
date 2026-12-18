"""Scoped per-image verification and published inference evidence for legacy ZIPs."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from models import AIInferenceRun, AIModelIntegration, DiseaseGrading, EncounterFile, Grade, GradingTask, PatientEncounters
from remote_inference.models import EncounterAIImageResult, EncounterAIInferenceRun, EncounterAITargetResult
from verify_remedio.access import classical_verification_files, consistent_verification_files

from .images import select_images
from .service import LegacyError, active_workflows, actor, scoped


@dataclass(frozen=True)
class ImageReview:
    side: str | None
    centering: str | None
    referral: str
    observation: str | None
    disposition: str
    reason: str | None

    @classmethod
    def parse(cls, payload):
        if not isinstance(payload, dict):
            raise LegacyError("Provide image review fields.")
        values = {}
        for key in ("side", "centering", "referral", "observation", "disposition", "reason"):
            value = payload.get(key, "")
            if not isinstance(value, str):
                raise LegacyError(f"Invalid {key} value.")
            values[key] = value.strip()
        if values["side"] not in {"", "right", "left", "cannot_tell"}:
            raise LegacyError("Choose a valid laterality.")
        if values["centering"] not in {"", "macula", "disk", "cannot_tell"}:
            raise LegacyError("Choose a valid fundus field.")
        if values["referral"] not in {"yes", "no", "missing"}:
            raise LegacyError("Choose a valid referral status.")
        if values["disposition"] not in {"included", "excluded"}:
            raise LegacyError("Choose whether to include or exclude the image.")
        if len(values["observation"]) > 2000 or len(values["reason"]) > 2000:
            raise LegacyError("Observation and ungradable reason must be 2,000 characters or fewer.")
        if values["disposition"] == "excluded" and not values["reason"]:
            raise LegacyError("Enter an ungradable reason to exclude the image.")
        return cls(
            values["side"] or None, values["centering"] or None, values["referral"],
            values["observation"] or None, values["disposition"],
            values["reason"] if values["disposition"] == "excluded" else None,
        )

    @classmethod
    def from_image(cls, image: EncounterFile):
        from remote_inference.dr_dme_service import normalize_eye

        return cls(
            normalize_eye(image.eye_side) or ("cannot_tell" if image.eye_side == "cannot_tell" else None),
            "disk" if image.centering == "disc" else image.centering, image.referral_needed_or_positive_image,
            image.verifier_observation, "excluded" if image.is_not_gradable else "included",
            image.not_gradable_reason,
        )

    def to_dict(self):
        return asdict(self)


def save_image_review(db, *, user_id: int, encounter_id: int, image_id: int, review: ImageReview) -> ImageReview:
    user = actor(db, user_id)
    encounter = scoped(db, user).filter(PatientEncounters.id == encounter_id).with_for_update(of=PatientEncounters).first()
    if encounter is None:
        raise LegacyError("ZIP encounter not found or outside your scope.", 404)
    image = classical_verification_files(db, db.query(EncounterFile), user).filter(
        EncounterFile.id == image_id, EncounterFile.patient_encounter_id == encounter_id,
    ).with_for_update(of=EncounterFile).first()
    if image is None:
        raise LegacyError("ZIP image not found or outside your scope.", 404)
    if active_workflows(db, encounter_id):
        raise LegacyError("Wait for the active WAI job before editing this image.", 409)
    tags_changed = (image.eye_side, image.centering) != (review.side, review.centering)
    restored = image.is_not_gradable and review.disposition == "included"
    image.eye_side = review.side
    image.centering = review.centering
    image.referral_needed_or_positive_image = review.referral
    image.verifier_observation = review.observation
    image.is_not_gradable = review.disposition == "excluded"
    image.not_gradable_reason = review.reason
    if (tags_changed or restored) and not image.is_not_gradable and (not image.eye_side or not image.centering):
        encounter.encounter_verified_status = "pending"
        encounter.encounter_verified_by = None
        encounter.encounter_verified_at = None
    return review


@dataclass(frozen=True)
class DRDMEResult:
    eye: str
    dr: str | None
    dme: str | None
    quality: str


@dataclass(frozen=True)
class WAIStatus:
    dr_dme_status: str
    eye_results: tuple[DRDMEResult, ...] = ()
    image_result: DRDMEResult | None = None
    glaucoma_status: str = "not_requested"
    glaucoma_result: str | None = None
    glaucoma_grades: int = 0
    glaucoma_images: int = 0


def _result(image: EncounterAIImageResult) -> DRDMEResult:
    outputs = {target.output_target.target_key: target.mapped_grade for target in image.target_results}
    return DRDMEResult(image.submitted_eye, outputs.get("dr"), outputs.get("dme"), image.quality_state)


def load_wai_status(db, *, encounter: PatientEncounters, selected_image_id: int) -> WAIStatus:
    """Summarize persisted provider evidence for an already scoped legacy encounter."""
    from remote_inference.dr_dme_service import PROVIDER
    from services.wadhwani_glaucoma_inference import WADHWANI_PROVIDER

    images = consistent_verification_files(encounter)
    image_ids = {image.id for image in images}
    eligible_ids = {image.image_id for image in select_images(encounter)[0]}
    active = active_workflows(db, encounter.id)
    dr_models = select(AIModelIntegration.ai_model_id).where(AIModelIntegration.provider == PROVIDER)
    dr_run = db.scalars(
        select(EncounterAIInferenceRun).options(
            selectinload(EncounterAIInferenceRun.image_results)
            .selectinload(EncounterAIImageResult.target_results)
            .selectinload(EncounterAITargetResult.output_target)
        ).where(
            EncounterAIInferenceRun.patient_encounter_id == encounter.id,
            EncounterAIInferenceRun.ai_model_id.in_(dr_models),
        ).order_by(EncounterAIInferenceRun.created_at.desc(), EncounterAIInferenceRun.id.desc()).limit(1)
    ).first()
    dr_outputs = [item for item in dr_run.image_results if item.encounter_file_id in image_ids] if dr_run else []
    primary = tuple(_result(item) for item in sorted(dr_outputs, key=lambda item: item.submitted_eye) if item.is_primary)
    selected = next((_result(item) for item in dr_outputs if item.encounter_file_id == selected_image_id), None)

    glaucoma_models = select(AIModelIntegration.ai_model_id).where(AIModelIntegration.provider == WADHWANI_PROVIDER)
    grades = {}
    for image_id, grade in db.execute(
        select(GradingTask.encounter_file_id, func.coalesce(Grade.grade_name, DiseaseGrading.impression))
        .join(Grade, Grade.task_id == GradingTask.id)
        .join(DiseaseGrading, DiseaseGrading.id == Grade.disease_grading_id)
        .where(
            GradingTask.encounter_file_id.in_(image_ids),
            Grade.ai_model_id.in_(glaucoma_models), Grade.role_slot == "ai",
        ).order_by(Grade.id.desc())
    ):
        grades.setdefault(image_id, grade)
    glaucoma_run = db.scalars(
        select(AIInferenceRun.status).join(GradingTask, GradingTask.id == AIInferenceRun.task_id).where(
            GradingTask.encounter_file_id == selected_image_id, AIInferenceRun.ai_model_id.in_(glaucoma_models),
        ).order_by(AIInferenceRun.id.desc()).limit(1)
    ).first()
    return WAIStatus(
        dr_dme_status=active.get("dr_dme") or (dr_run.status if dr_run else "not_requested"),
        eye_results=primary,
        image_result=selected,
        glaucoma_status=glaucoma_run or ("success" if selected_image_id in grades else active.get("glaucoma", "not_requested")),
        glaucoma_result=grades.get(selected_image_id),
        glaucoma_grades=len(eligible_ids & grades.keys()),
        glaucoma_images=len(eligible_ids),
    )


def read_image_review(db, *, user_id: int, encounter_id: int, image_id: int) -> tuple[ImageReview, WAIStatus]:
    user = actor(db, user_id)
    encounter = scoped(db, user).filter(PatientEncounters.id == encounter_id).first()
    if encounter is None:
        raise LegacyError("ZIP encounter not found or outside your scope.", 404)
    image = next((row for row in consistent_verification_files(encounter) if row.id == image_id), None)
    if image is None:
        raise LegacyError("ZIP image not found or outside your scope.", 404)
    return ImageReview.from_image(image), load_wai_status(db, encounter=encounter, selected_image_id=image_id)
