"""Quota-aware negative-control allocation using locked runtime package metadata."""
from __future__ import annotations

import logging
from copy import deepcopy
from dataclasses import asdict, dataclass

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import aliased, selectinload

from auth.utils import utcnow
from models import EncounterSetGradingPackage, EncounterSetImage, GradingTask, PatientEncounters
from upload_profiles.image_task_routing import image_metadata_matches_rule
from upload_profiles.models import UploadProfile, UploadProfileEncounterSetType

KEY = "negative_control_sampling"
logger = logging.getLogger(__name__)


def saved_ledger(encounter, code: str) -> dict | None:
    return deepcopy(((encounter.metadata_json or {}).get(KEY) or {}).get("by_package", {}).get(code))


def _save_ledger(encounter, package, ledger: dict) -> None:
    package.metadata_json = {**(package.metadata_json or {}), KEY: deepcopy(ledger)}
    metadata = deepcopy(encounter.metadata_json or {})
    history = metadata.setdefault(KEY, {"version": 1, "by_package": {}})
    history.setdefault("by_package", {})[package.code] = deepcopy(ledger)
    encounter.metadata_json = metadata


def preserve_sampling_history(encounter, packages) -> None:
    """Keep quota history across explicit package rebuild/reopen operations."""
    for package in packages:
        frozen = (package.policy_snapshot_json or {}).get("package", {})
        policies = frozen.get("image_scheme_policies", {})
        ledger = (package.metadata_json or {}).get(KEY)
        if ledger is None and not any(mode in {"positive_plus_negative_controls", "wai_or_remidio_positive_plus_negative_controls"} for mode in policies.values()):
            continue
        _save_ledger(encounter, package, ledger or {"version": 1, "legacy_unattributed": True, "by_disease": {}})


@dataclass(frozen=True)
class SamplingResult:
    positive_package_id: int
    disease_id: int
    requested: int
    selected: int | None
    shortfall: int | None
    reason: str
    created_records: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def _log_result(result: SamplingResult, previous: dict) -> None:
    if (previous.get("selected"), previous.get("shortfall"), previous.get("reason")) == (result.selected, result.shortfall, result.reason):
        return
    logger.log(logging.INFO if result.reason == "complete" else logging.WARNING,
               "negative_control_sampling positive_package=%s disease=%s requested=%s selected=%s shortfall=%s reason=%s",
               result.positive_package_id, result.disease_id, result.requested, result.selected, result.shortfall, result.reason)


def summaries(packages) -> tuple[SamplingResult, ...]:
    """Expose counts and reasons without publishing allocation inventories."""
    results = []
    for package in packages:
        ledger = (package.metadata_json or {}).get(KEY) or {}
        for disease_id, row in (ledger.get("by_disease") or {}).items():
            results.append(SamplingResult(package.id, int(disease_id), row["requested"], row.get("selected"), row.get("shortfall"), row["reason"]))
    return tuple(results)


def allocate_controls(db, *, positive_encounter, disease_id: int, package_config: dict,
                      controls_per_positive: int, candidate_encounter_ids: tuple[int, ...] | None = None,
                      allow_legacy_initialization: bool = False) -> SamplingResult:
    """Allocate only the quota deficit. Caller owns the enclosing transaction.

    Positive package row locks serialize retries. Candidate encounter locks keep
    concurrent positives from claiming the same control. Existing assignments
    are persisted on both packages in their JSONB metadata, alongside the frozen
    policy. Historical packages without provenance are never blindly resampled.
    """
    from . import task_service as rules

    requested = max(0, min(20, int(controls_per_positive or 0)))
    db.flush()
    positive_encounter = db.query(PatientEncounters).filter_by(id=positive_encounter.id).with_for_update().populate_existing().one()
    package = db.query(EncounterSetGradingPackage).filter_by(
        patient_encounter_id=positive_encounter.id, code=package_config["code"]
    ).with_for_update().populate_existing().one()
    frozen = (package.policy_snapshot_json or {}).get("package", {})
    frozen_quotas = frozen.get("image_scheme_negative_controls_per_positive", {})
    requested = int(frozen_quotas.get(str(disease_id), frozen_quotas.get(disease_id, requested)))
    ledger = saved_ledger(positive_encounter, package.code) or deepcopy((package.metadata_json or {}).get(KEY))
    if ledger is None:
        ledger = {"version": 1, "legacy_unattributed": not allow_legacy_initialization, "by_disease": {}}
    if ledger.get("legacy_unattributed") and allow_legacy_initialization:
        ledger = {"version": 1, "by_disease": {}}
    rows = ledger.setdefault("by_disease", {})
    old = rows.get(str(disease_id), {})
    # Freeze the first recorded quota; later profile edits must not rewrite it.
    requested = int(old.get("requested", requested))
    if ledger.get("legacy_unattributed"):
        result = SamplingResult(package.id, disease_id, requested, None, None, "legacy_unattributed")
        rows[str(disease_id)] = result.to_dict()
        _save_ledger(positive_encounter, package, ledger)
        db.flush()
        _log_result(result, old)
        return result
    assigned = list(old.get("control_encounter_ids", []))
    control_packages = list(old.get("control_package_ids", []))
    if assigned:
        controls = {row.id: row for row in db.query(EncounterSetGradingPackage).filter(EncounterSetGradingPackage.id.in_(control_packages))}
        if len(control_packages) != len(assigned) or any(control_id not in controls or controls[control_id].patient_encounter_id != encounter_id for encounter_id, control_id in zip(assigned, control_packages)):
            result = SamplingResult(package.id, disease_id, requested, None, None, "assignment_needs_review")
            rows[str(disease_id)] = {**old, **result.to_dict()}
            _save_ledger(positive_encounter, package, ledger)
            db.flush()
            _log_result(result, old)
            return result
    created = 0
    busy = 0
    if len(assigned) < requested:
        used_image = aliased(EncounterSetImage)
        used_task = aliased(GradingTask)
        used = exists(select(used_task.id).outerjoin(used_image, used_task.encounter_set_image_id == used_image.id).where(
            used_task.task_source == "profile_package_negative_control",
            used_task.disease_id == disease_id,
            or_(used_task.patient_encounter_id == PatientEncounters.id, used_image.patient_encounter_id == PatientEncounters.id),
        ))
        image_available = exists(select(EncounterSetImage.id).where(
            EncounterSetImage.patient_encounter_id == PatientEncounters.id,
            EncounterSetImage.asset_kind == "clinical_image", EncounterSetImage.creates_task.is_(True),
            EncounterSetImage.visible_to_grader.is_(True), EncounterSetImage.is_reviewed.is_(True),
            EncounterSetImage.is_not_gradable.is_(False),
        ))
        has_package = exists(select(EncounterSetGradingPackage.id).where(
            EncounterSetGradingPackage.patient_encounter_id == PatientEncounters.id,
            EncounterSetGradingPackage.code == package_config["code"],
        ))
        pool = db.query(PatientEncounters).filter(
            PatientEncounters.id != positive_encounter.id,
            PatientEncounters.is_set_based.is_(True), PatientEncounters.encounter_verified_status == "verified",
            PatientEncounters.lab_unit_id == positive_encounter.lab_unit_id,
            PatientEncounters.project_id == positive_encounter.project_id,
            PatientEncounters.upload_profile_id == positive_encounter.upload_profile_id,
            ~used, ~has_package, image_available,
        )
        if candidate_encounter_ids is not None:
            pool = pool.filter(PatientEncounters.id.in_(candidate_encounter_ids)).order_by(PatientEncounters.id)
        else:
            pool = pool.order_by(func.random())
        # Exhaustive randomized inventory, not an arbitrary pre-eligibility LIMIT.
        candidates = pool.options(
            selectinload(PatientEncounters.encounter_set_images),
            selectinload(PatientEncounters.upload_profile).selectinload(UploadProfile.encounter_set_types).selectinload(UploadProfileEncounterSetType.encounter_set_type),
        ).all()
        positive_config = rules._active_encounter_set_type_config(positive_encounter)
        for candidate in candidates:
            if len(assigned) >= requested:
                break
            if candidate.id in assigned:
                continue
            # Do not lock another positive merely to reject it: it may be
            # running its own allocation transaction concurrently.
            if not rules._encounter_is_negative_for_disease(db, candidate, disease_id):
                continue
            # Refresh mutable eligibility under the candidate lock. SKIP LOCKED
            # prevents cross-positive lock cycles; contention is reported, not
            # mislabelled as genuine candidate exhaustion.
            candidate = db.query(PatientEncounters).filter_by(id=candidate.id).with_for_update(skip_locked=True).populate_existing().first()
            if candidate is None:
                busy += 1
                continue
            if candidate.encounter_verified_status != "verified" or candidate.project_id != positive_encounter.project_id or candidate.lab_unit_id != positive_encounter.lab_unit_id or candidate.upload_profile_id != positive_encounter.upload_profile_id:
                continue
            candidate_config = rules._active_encounter_set_type_config(candidate)
            if not positive_config or not candidate_config or candidate_config.encounter_set_type_id != positive_config.encounter_set_type_id:
                continue
            if not rules._encounter_is_negative_for_disease(db, candidate, disease_id):
                continue
            if rules._encounter_has_incompatible_runtime_package(db, candidate_id=candidate.id, package_config=package_config):
                continue
            if str(disease_id) in (candidate.metadata_json or {}).get("negative_control_claims", {}):
                continue
            if rules._encounter_has_negative_control_tasks(db, candidate.id, disease_id):
                continue
            # Existing positive/legacy packages cannot count as a newly assigned
            # control merely because all their tasks already happen to exist.
            existing = db.query(EncounterSetGradingPackage).filter_by(patient_encounter_id=candidate.id, code=package_config["code"]).first()
            if existing is not None:
                continue
            images = db.query(EncounterSetImage).filter_by(patient_encounter_id=candidate.id).with_for_update().populate_existing().all()
            linked = package_config["grading_mode"] == "disease_specific"
            routing_id = (package_config.get("root_scope_disease_id") if linked else disease_id) or disease_id
            matching = [image for image in images if image.asset_kind == "clinical_image" and image.creates_task and image.visible_to_grader and image.is_reviewed and not image.is_not_gradable and image_metadata_matches_rule(image.metadata_json, package_config["image_scheme_metadata_rules"].get(routing_id))]
            if not matching:
                continue
            # Use a separate config copy so creating a control cannot mutate the
            # positive's frozen scopes or leave a stale _created flag behind.
            control_config = deepcopy(package_config)
            control = rules._get_or_create_runtime_package(db, candidate, control_config)
            if control_config.pop("_created", False):
                created += 1
            image_diseases = {did for scope in control_config["scopes"] for did in scope["image_grading_scheme_ids"]} if linked else {disease_id}
            for scope_config in control_config["scopes"]:
                if rules._get_or_create_package_task(db, package=control, encounter=candidate, disease_id=scope_config["encounter_grading_scheme_id"], target_level="encounter", source="profile_package_negative_control", scope=rules._runtime_scope(control, scope_config)):
                    created += 1
            for image in matching:
                for image_disease in image_diseases:
                    scope_config = next(scope for scope in control_config["scopes"] if image_disease in scope["image_grading_scheme_ids"])
                    if rules._get_or_create_package_task(db, package=control, encounter=candidate, disease_id=image_disease, target_level="image", source="profile_package_negative_control", scope=rules._runtime_scope(control, scope_config), image=image):
                        created += 1
            control_metadata = deepcopy(control.metadata_json or {})
            control_metadata["negative_control_assignment"] = {"positive_encounter_id": positive_encounter.id, "positive_package_code": package.code, "positive_package_id": package.id, "disease_id": disease_id, "assigned_at": utcnow().isoformat()}
            control.metadata_json = control_metadata
            candidate_metadata = deepcopy(candidate.metadata_json or {})
            claims = candidate_metadata.setdefault("negative_control_claims", {})
            for claimed_disease in image_diseases:
                claims[str(claimed_disease)] = {"positive_encounter_id": positive_encounter.id, "positive_package_code": package.code, "positive_package_id": package.id, "control_package_id": control.id}
            candidate.metadata_json = candidate_metadata
            assigned.append(candidate.id)
            control_packages.append(control.id)
            # Make claims/tasks visible to subsequent disease allocations in
            # this transaction even when the caller disabled autoflush.
            db.flush()
    shortfall = max(0, requested - len(assigned))
    reason = "complete" if not shortfall else "candidates_busy" if busy else "candidate_pool_exhausted"
    result = SamplingResult(package.id, disease_id, requested, len(assigned), shortfall, reason, created)
    rows[str(disease_id)] = {**result.to_dict(), "control_encounter_ids": assigned, "control_package_ids": control_packages, "updated_at": utcnow().isoformat()}
    _save_ledger(positive_encounter, package, ledger)
    db.flush()
    _log_result(result, old)
    return result
