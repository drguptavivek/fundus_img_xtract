"""Automated AI inference policy for EncounterSet images."""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import selectinload

from db_transaction_manager import transaction_scope
from job_store import db_create_job
from models import AIInferenceRun, AIModelIntegration, EncounterSetGradingPackage, Grade, GradingTask, Job, JobItem, PatientEncounters
from remote_inference.models import DiseaseReportLinkage, ProjectAutomatedRemoteInferenceRule
from utils.celery_helpers import enqueue_task
from utils.celery_queue_config import SCREENING_INFERENCE_QUEUE

LOGGER = logging.getLogger(__name__)
DISC_FOCUSED_IMAGE_TERMS = (
    "disc",
    "disk",
    "optic disc",
    "optic disk",
    "optic nerve head",
    "onh",
)
MACULA_FOCUSED_IMAGE_TERMS = (
    "macula",
    "macular",
    "fovea",
    "foveal",
    "posterior pole",
)


def create_wadhwani_task_ids_for_encounter(
    db,
    encounter: PatientEncounters,
    *,
    trigger_timing: str | None = None,
    include_all_trigger_timings: bool = False,
) -> list[int]:
    """Create/reuse Glaucoma image tasks for configured EncounterSet Wadhwani inference."""
    if not encounter.upload_profile_id and not encounter.project_id:
        return []
    applicable_workflows: list[ProjectAutomatedRemoteInferenceRule] = []
    workflow_disease_scopes: dict[int, str] = {}
    project_rules = _active_project_rules(
        db,
        encounter,
        trigger_timing,
        include_all_trigger_timings=include_all_trigger_timings,
    )
    if project_rules:
        for row in project_rules:
            scope = _remote_rule_task_scope(db, encounter, row)
            if scope is None:
                continue
            applicable_workflows.append(row)
            if workflow_disease_scopes.get(row.disease_id) != "all":
                workflow_disease_scopes[row.disease_id] = scope
    if not workflow_disease_scopes:
        return []

    task_ids: list[int] = []
    wai_gated_disease_ids = _wai_gated_disease_ids(db, encounter)
    for image in sorted(encounter.encounter_set_images or [], key=lambda item: (item.spatial_position, item.id)):
        if (
            image.asset_kind != "clinical_image"
            or not image.creates_task
            or not image.visible_to_grader
            or image.is_not_gradable
        ):
            continue
        for disease_id, scope in sorted(workflow_disease_scopes.items()):
            if scope == "disc" and not _is_disc_focused_encounter_set_image(image):
                continue
            if scope == "macula" and not _is_macula_focused_encounter_set_image(image):
                continue
            if scope == "disc_or_macula" and not _is_disc_or_macula_focused_encounter_set_image(image):
                continue
            task = (
                db.query(GradingTask)
                .filter(
                    GradingTask.encounter_set_image_id == image.id,
                    GradingTask.disease_id == disease_id,
                )
                .first()
            )
            if task is None:
                task = GradingTask(
                    encounter_set_image_id=image.id,
                    disease_id=disease_id,
                    lab_unit_id=encounter.lab_unit_id,
                    source_upload_profile_id=encounter.upload_profile_id,
                    state="ai_pending" if disease_id in wai_gated_disease_ids else "pending",
                    grading_target_level="image",
                    task_source="encounter_set_ai_inference",
                )
                db.add(task)
                db.flush()
            task_ids.append(task.id)
    return queueable_wadhwani_task_ids(db, task_ids, applicable_workflows)


def _wai_gated_disease_ids(db, encounter: PatientEncounters) -> set[int]:
    """Return diseases whose AI tasks must stay hidden until positive."""
    if not encounter.upload_profile_id:
        return set()
    from upload_profiles.models import (
        UploadProfileEncounterSetType,
        UploadProfileEncounterSetTypeGradingPackage,
        UploadProfileEncounterSetTypePackageImageScheme,
    )

    return {
        row[0]
        for row in db.query(UploadProfileEncounterSetTypePackageImageScheme.disease_id)
        .join(UploadProfileEncounterSetTypeGradingPackage)
        .join(UploadProfileEncounterSetType)
        .filter(
            UploadProfileEncounterSetType.upload_profile_id == encounter.upload_profile_id,
            UploadProfileEncounterSetType.active.is_(True),
            UploadProfileEncounterSetTypeGradingPackage.active.is_(True),
            UploadProfileEncounterSetTypePackageImageScheme.active.is_(True),
            UploadProfileEncounterSetTypePackageImageScheme.auto_create_policy
            == "wai_or_remidio_positive_plus_negative_controls",
        )
        .all()
    }


def queueable_wadhwani_task_ids(db, task_ids: list[int], workflows: list[ProjectAutomatedRemoteInferenceRule]) -> list[int]:
    if not task_ids:
        return []
    model_ids = {workflow.ai_model_id for workflow in workflows}
    if not model_ids:
        return []
    already_graded = {
        row[0]
        for row in db.query(Grade.task_id)
        .filter(Grade.task_id.in_(task_ids), Grade.role_slot == "ai", Grade.ai_model_id.in_(model_ids))
        .all()
    }
    already_running = {
        row[0]
        for row in db.query(AIInferenceRun.task_id)
        .filter(
            AIInferenceRun.task_id.in_(task_ids),
            AIInferenceRun.ai_model_id.in_(model_ids),
            AIInferenceRun.status.in_(["queued", "running", "success"]),
        )
        .all()
    }
    # A broker message can be queued before the worker creates inference runs.
    filenames = {f"task:{task_id}": task_id for task_id in task_ids}
    pending_items = db.query(JobItem.filename).join(Job).filter(
        Job.upload_type == "encounter_set_wadhwani_inference",
        Job.status.in_(["queued", "processing"]),
        JobItem.state.in_(["queued", "processing"]),
        JobItem.filename.in_(filenames),
    ).all()
    excluded = already_graded | already_running | {filenames[name] for (name,) in pending_items}
    return [task_id for task_id in task_ids if task_id not in excluded]


def enqueue_wadhwani_for_task_ids(
    task_ids: list[int] | tuple[int, ...],
    *,
    user_id: int | None,
    username: str | None,
    remote_addr: str | None,
    lab_unit_id: int | None,
    project_id: int | None,
    upload_profile_id: int | None,
    delivery_priority: int | None = None,
    delivery_queue: str | None = None,
) -> str | None:
    if not task_ids:
        return None
    job_token = db_create_job(
        [f"task:{task_id}" for task_id in task_ids],
        [],
        uploader_user_id=user_id,
        uploader_username=username,
        uploader_ip=remote_addr,
        lab_unit_id=lab_unit_id,
        project_id=project_id,
        upload_type="encounter_set_wadhwani_inference",
        upload_kind="encounter_set",
        upload_profile_id=upload_profile_id,
    )
    enqueue_task(
        "celery_tasks.tasks.wadhwani_tasks.run_wadhwani_glaucoma_batch_task",
        job_token,
        list(task_ids),
        user_id=user_id,
        delivery_priority=delivery_priority,
        delivery_queue=delivery_queue,
    )
    return job_token


def enqueue_wadhwani_for_encounter_ids(
    encounter_ids: list[int] | tuple[int, ...],
    *,
    trigger_timing: str | None = None,
    user_id: int | None = None,
    username: str | None = None,
    remote_addr: str | None = None,
    include_all_trigger_timings: bool = False,
    delivery_priority: int | None = None,
    delivery_queue: str | None = None,
) -> dict[str, Any]:
    queued = 0
    job_tokens: list[str] = []
    with transaction_scope() as db:
        encounters = (
            db.query(PatientEncounters)
            .options(
                selectinload(PatientEncounters.encounter_set_images),
                selectinload(PatientEncounters.encounter_set_attachments),
            )
            .filter(PatientEncounters.id.in_(set(encounter_ids)))
            .all()
        )
        rows = []
        for encounter in encounters:
            task_ids = create_wadhwani_task_ids_for_encounter(
                db,
                encounter,
                trigger_timing=trigger_timing,
                include_all_trigger_timings=include_all_trigger_timings,
            )
            if task_ids:
                rows.append((encounter.id, encounter.lab_unit_id, encounter.project_id, encounter.upload_profile_id, task_ids))
        db.flush()
    for _encounter_id, lab_unit_id, project_id, upload_profile_id, task_ids in rows:
        job_token = enqueue_wadhwani_for_task_ids(
            task_ids,
            user_id=user_id,
            username=username,
            remote_addr=remote_addr,
            lab_unit_id=lab_unit_id,
            project_id=project_id,
            upload_profile_id=upload_profile_id,
            delivery_priority=delivery_priority,
            delivery_queue=delivery_queue,
        )
        if job_token:
            queued += len(task_ids)
            job_tokens.append(job_token)
    return {"wadhwani_tasks_queued": queued, "wadhwani_job_tokens": job_tokens}


def encounter_ids_from_ingest_result(result: dict[str, Any]) -> list[int]:
    """Extract affected encounters from direct and project-sync ingest shapes."""
    encounter_ids: set[int] = set()
    exam_groups = [result.get("exams") or []]
    for group in result.get("groups") or []:
        if not isinstance(group, dict):
            continue
        ingest = group.get("ingest") if isinstance(group.get("ingest"), dict) else {}
        exam_groups.append(ingest.get("exams") or [])

    for exam in (exam for exams in exam_groups for exam in exams):
        if not isinstance(exam, dict):
            continue
        encounter_id = exam.get("patient_encounter_id")
        if encounter_id:
            encounter_ids.add(int(encounter_id))
        for image in exam.get("images") or []:
            if isinstance(image, dict) and image.get("patient_encounter_id"):
                encounter_ids.add(int(image["patient_encounter_id"]))
        for report in exam.get("reports") or []:
            if isinstance(report, dict) and report.get("patient_encounter_id"):
                encounter_ids.add(int(report["patient_encounter_id"]))
    return sorted(encounter_ids)


def enqueue_arriving_encounter_inference(
    encounter_ids: list[int], *, user_id: int | None = None, prospective: bool = False,
) -> dict[str, int]:
    """Submit saved encounters through the project's configured intake workflows."""
    from remote_inference.encounter_service import enqueue_automatic_encounters

    summary = {"wadhwani_tasks_queued": 0, "madhunetra_encounters_queued": 0}
    if not encounter_ids:
        return summary
    delivery_queue = SCREENING_INFERENCE_QUEUE if prospective else None
    try:
        glaucoma = enqueue_wadhwani_for_encounter_ids(
            encounter_ids, trigger_timing="on_image_received", user_id=user_id, delivery_queue=delivery_queue,
        )
        summary["wadhwani_tasks_queued"] = glaucoma["wadhwani_tasks_queued"]
    except Exception:
        LOGGER.exception("Failed to queue incoming encounters for WAI glaucoma inference")
        summary["wadhwani_queue_errors"] = 1
    try:
        dr_dme = enqueue_automatic_encounters(encounter_ids, user_id=user_id, delivery_queue=delivery_queue)
        summary["madhunetra_encounters_queued"] = dr_dme["madhunetra_encounters_queued"]
    except Exception:
        LOGGER.exception("Failed to queue incoming encounters for WAI DR/DME inference")
        summary["madhunetra_queue_errors"] = 1
    return summary


def encounter_set_report_evidence(encounter: PatientEncounters) -> set[str]:
    evidence: set[str] = set()
    for attachment in encounter.encounter_set_attachments or []:
        metadata = attachment.metadata_json or {}
        report_type = str(metadata.get("remidio_report_type") or attachment.asset_kind or "").lower()
        ocr = metadata.get("ocr") if isinstance(metadata.get("ocr"), dict) else {}
        if "dr" in report_type or isinstance(ocr.get("dr_report"), dict):
            evidence.add("dr")
        if "glaucoma" in report_type or isinstance(ocr.get("glaucoma_report"), dict):
            evidence.add("glaucoma_report")
            evidence.add("glaucoma")
    if any(_is_disc_focused_encounter_set_image(image) for image in encounter.encounter_set_images or []):
        evidence.add("glaucoma_disc_image")
        evidence.add("glaucoma")
    return evidence


def _active_project_rules(
    db,
    encounter: PatientEncounters,
    trigger_timing: str | None,
    *,
    include_all_trigger_timings: bool = False,
) -> list[ProjectAutomatedRemoteInferenceRule]:
    if not encounter.project_id:
        return []
    query = (
        db.query(ProjectAutomatedRemoteInferenceRule)
        .join(AIModelIntegration, AIModelIntegration.ai_model_id == ProjectAutomatedRemoteInferenceRule.ai_model_id)
        .filter(
            ProjectAutomatedRemoteInferenceRule.project_id == encounter.project_id,
            ProjectAutomatedRemoteInferenceRule.upload_kind == "encounter_set",
            ProjectAutomatedRemoteInferenceRule.active.is_(True),
            AIModelIntegration.provider == "wadhwani_glaucoma",
            AIModelIntegration.is_enabled.is_(True),
        )
        .order_by(ProjectAutomatedRemoteInferenceRule.display_order, ProjectAutomatedRemoteInferenceRule.id)
    )
    if include_all_trigger_timings:
        pass
    elif trigger_timing:
        query = query.filter(ProjectAutomatedRemoteInferenceRule.trigger_timing == trigger_timing)
    else:
        query = query.filter(ProjectAutomatedRemoteInferenceRule.trigger_timing == "on_image_received")
    return query.all()


def _remote_rule_task_scope(db, encounter: PatientEncounters, rule: ProjectAutomatedRemoteInferenceRule) -> str | None:
    if not _encounter_eligibility_applies(db, encounter, rule):
        return None
    if rule.image_selection == "disc_focused_images":
        return "disc"
    if rule.image_selection == "macula_focused_images":
        return "macula"
    if rule.image_selection == "disc_or_macula_images":
        return "disc_or_macula"
    return "all"


def _encounter_eligibility_applies(db, encounter: PatientEncounters, rule: ProjectAutomatedRemoteInferenceRule) -> bool:
    report_types = _encounter_report_types(encounter)
    if rule.encounter_eligibility == "always":
        return True
    if rule.encounter_eligibility == "if_any_report_present":
        return bool(report_types)
    matching_report = _matching_report_present(db, rule.disease_id, report_types)
    if rule.encounter_eligibility == "if_matching_report_present":
        return matching_report
    if rule.encounter_eligibility == "if_matching_report_absent":
        return _has_report_linkage(db, rule.disease_id) and not matching_report
    return False


def _matching_report_present(db, disease_id: int, report_types: set[str]) -> bool:
    linked_report_types = {
        row[0]
        for row in db.query(DiseaseReportLinkage.report_type)
        .filter(
            DiseaseReportLinkage.disease_id == disease_id,
            DiseaseReportLinkage.report_source == "remidio",
            DiseaseReportLinkage.active.is_(True),
        )
        .all()
    }
    if not linked_report_types:
        return False
    return bool(linked_report_types.intersection(report_types))


def _has_report_linkage(db, disease_id: int) -> bool:
    return (
        db.query(DiseaseReportLinkage.id)
        .filter(
            DiseaseReportLinkage.disease_id == disease_id,
            DiseaseReportLinkage.report_source == "remidio",
            DiseaseReportLinkage.active.is_(True),
        )
        .first()
        is not None
    )


def _encounter_report_types(encounter: PatientEncounters) -> set[str]:
    report_types: set[str] = set()
    for attachment in encounter.encounter_set_attachments or []:
        metadata = attachment.metadata_json or {}
        report_type = str(metadata.get("remidio_report_type") or attachment.asset_kind or "").lower()
        ocr = metadata.get("ocr") if isinstance(metadata.get("ocr"), dict) else {}
        if "dr" in report_type or isinstance(ocr.get("dr_report"), dict):
            report_types.add("dr")
        if "amd" in report_type or isinstance(ocr.get("amd_report"), dict):
            report_types.add("amd")
        if "glaucoma" in report_type or isinstance(ocr.get("glaucoma_report"), dict):
            report_types.add("glaucoma")
    return report_types


def _is_disc_focused_encounter_set_image(image) -> bool:
    if getattr(image, "asset_kind", None) != "clinical_image":
        return False
    metadata = image.metadata_json or {}
    if not isinstance(metadata, dict):
        return False
    for value in _image_focus_text_values(metadata):
        normalized = _normalize_disc_focus_text(value)
        if not normalized:
            continue
        tokens = set(normalized.split())
        if normalized in DISC_FOCUSED_IMAGE_TERMS:
            return True
        if tokens.intersection({"disc", "disk", "onh"}):
            return True
        if any(term in normalized for term in ("optic disc", "optic disk", "optic nerve head")):
            return True
    return False


def _normalize_disc_focus_text(value: Any) -> str:
    if value is None:
        return ""
    normalized = str(value).strip().lower()
    return normalized.replace("_", " ").replace("-", " ")


def _image_focus_text_values(metadata: dict[str, Any]) -> list[Any]:
    return [
        metadata.get("fundus_field"),
        metadata.get("field"),
        metadata.get("focus"),
        metadata.get("centering"),
        metadata.get("image_segment"),
        metadata.get("segment"),
        metadata.get("image_type"),
        metadata.get("type"),
        metadata.get("image_variant"),
    ]


def ai_workflow_policy_applies(policy: str | None, evidence: set[str]) -> bool:
    if policy == "remidio_glaucoma_report_present":
        return "glaucoma" in evidence
    if policy == "never":
        return False
    return True


def _ai_workflow_task_scope(policy: str | None, evidence: set[str]) -> str | None:
    if policy == "never":
        return None
    if policy != "remidio_glaucoma_report_present":
        return "all"
    if "glaucoma_report" in evidence:
        return "disc_or_macula"
    if "glaucoma_disc_image" in evidence:
        return "disc"
    return None


def _is_disc_or_macula_focused_encounter_set_image(image) -> bool:
    return _is_disc_focused_encounter_set_image(image) or _is_macula_focused_encounter_set_image(image)


def _is_macula_focused_encounter_set_image(image) -> bool:
    if getattr(image, "asset_kind", None) != "clinical_image":
        return False
    metadata = image.metadata_json or {}
    if not isinstance(metadata, dict):
        return False
    text_values = _image_focus_text_values(metadata)
    for value in text_values:
        normalized = _normalize_disc_focus_text(value)
        if not normalized:
            continue
        tokens = set(normalized.split())
        if normalized in MACULA_FOCUSED_IMAGE_TERMS:
            return True
        if tokens.intersection({"macula", "macular", "fovea", "foveal"}):
            return True
        if "posterior pole" in normalized:
            return True
    return False
