"""EncounterSet grading task creation shared by verification and background jobs."""
from __future__ import annotations

from sqlalchemy import func, or_
from models import Disease, EncounterSetGradingPackage, EncounterSetGradingScope, EncounterSetImage, GradingTask, PatientEncounters
from encounter_sets.grading_policy import EncounterSetPackagePolicyDTO, EncounterSetScopePolicyDTO, freeze_policy_snapshot, package_policy_from_model
from upload_profiles.models import PatientEncounterTargetDisease, UploadProfileEncounterSetType
from upload_profiles.image_task_routing import image_metadata_matches_rule

def _active_encounter_set_type_config(encounter: PatientEncounters) -> UploadProfileEncounterSetType | None:
    if not encounter.upload_profile:
        return None
    active_configs = [
        config
        for config in encounter.upload_profile.encounter_set_types
        if config.active and config.encounter_set_type and config.encounter_set_type.active
    ]
    if not active_configs:
        return None
    if len(active_configs) == 1:
        return active_configs[0]
    metadata = encounter.metadata_json or {}
    type_id = metadata.get("encounter_set_type_id")
    if type_id:
        for config in active_configs:
            if config.encounter_set_type_id == type_id:
                return config
    return active_configs[0]

def _create_verified_encounter_set_tasks(
    db,
    encounter: PatientEncounters,
    *,
    create_negative_controls: bool = True,
    adopt_unscoped_task_ids: frozenset[int] | None = None,
) -> int:
    """Create package-scoped grading tasks for a verified EncounterSet."""
    if encounter.encounter_verified_status == "excluded":
        return 0

    config = _active_encounter_set_type_config(encounter)
    images = (
        db.query(EncounterSetImage)
        .filter(EncounterSetImage.patient_encounter_id == encounter.id)
        .order_by(EncounterSetImage.spatial_position)
        .all()
    )
    eligible_images = [
        image for image in images
        if image.asset_kind == "clinical_image"
        and image.creates_task
        and image.visible_to_grader
        and image.is_reviewed
        and not image.is_not_gradable
    ]
    report_evidence = _encounter_set_report_evidence(encounter)
    package_configs = _encounter_set_package_configs(db, config, encounter)

    created = 0
    for package_config in package_configs:
        existing_package = (
            db.query(EncounterSetGradingPackage)
            .filter(
                EncounterSetGradingPackage.patient_encounter_id == encounter.id,
                EncounterSetGradingPackage.code == package_config["code"],
            )
            .first()
        )
        if existing_package is not None:
            _restore_frozen_runtime_config(existing_package, package_config)
        sampling_scheme_ids = {
            disease_id
            for disease_id, policy in package_config["image_scheme_policies"].items()
            if policy in {"positive_plus_negative_controls", "wai_or_remidio_positive_plus_negative_controls"}
        }
        # Check every sampling-gated disease's own positivity independently - a linked
        # child (for example DME) must be able to trigger task creation on its own, not
        # only when the root (DR) is separately marked positive.
        positive_control_scheme_ids = sorted(
            disease_id
            for disease_id in sampling_scheme_ids
            if _encounter_is_positive_for_disease(db, encounter, disease_id)
        )
        image_scheme_ids = sorted(
            {
                disease_id
                for disease_id, policy in package_config["image_scheme_policies"].items()
                if _image_scheme_policy_applies(policy, report_evidence)
            }
        ) + positive_control_scheme_ids
        image_scheme_ids = sorted(set(image_scheme_ids))
        root_scope_disease_id = package_config.get("root_scope_disease_id")
        if package_config["grading_mode"] == "disease_specific" and (
            root_scope_disease_id in image_scheme_ids or positive_control_scheme_ids
        ):
            # Linked scopes are one allocation unit. If any disease in the package
            # applies - the root (DR) or a linked child (DME) - every linked image
            # scheme is created for the same constituent images.
            image_scheme_ids = sorted({
                disease_id
                for scope in package_config["scopes"]
                for disease_id in scope["image_grading_scheme_ids"]
            })
        encounter_scheme_ids = sorted(set(package_config["encounter_scheme_ids"]))
        if sampling_scheme_ids and not image_scheme_ids:
            # A sampled negative remains dormant until a positive EncounterSet
            # explicitly selects it as a control. Do not expose an orphaned
            # encounter-only package while its image tasks are deferred.
            continue
        if not encounter_scheme_ids and (not image_scheme_ids or not eligible_images):
            continue

        package = _get_or_create_runtime_package(db, encounter, package_config)
        if package_config.get("_created"):
            created += 1
            package_config.pop("_created", None)

        scope_by_encounter_scheme_id = {
            scope["encounter_grading_scheme_id"]: scope
            for scope in package_config["scopes"]
        }
        for disease_id in encounter_scheme_ids:
            scope = scope_by_encounter_scheme_id[disease_id]
            if _get_or_create_package_task(
                db,
                package=package,
                encounter=encounter,
                disease_id=disease_id,
                target_level="encounter",
                source=package_config["source"],
                scope=_runtime_scope(package, scope),
                adopt_unscoped_task_ids=adopt_unscoped_task_ids,
            ):
                created += 1

        for image in eligible_images:
            for disease_id in image_scheme_ids:
                scope = next(
                    scope
                    for scope in package_config["scopes"]
                    if disease_id in scope["image_grading_scheme_ids"]
                )
                routing_disease_id = (
                    package_config.get("root_scope_disease_id")
                    if package_config["grading_mode"] == "disease_specific"
                    else disease_id
                ) or disease_id
                if not image_metadata_matches_rule(
                    image.metadata_json,
                    package_config["image_scheme_metadata_rules"].get(routing_disease_id),
                ):
                    continue
                if _get_or_create_package_task(
                    db,
                    package=package,
                    encounter=encounter,
                    disease_id=disease_id,
                    target_level="image",
                    source=package_config["source"],
                    image=image,
                    scope=_runtime_scope(package, scope),
                    adopt_unscoped_task_ids=adopt_unscoped_task_ids,
                ):
                    created += 1
        if create_negative_controls:
            for disease_id in positive_control_scheme_ids:
                created += _create_negative_control_tasks_for_positive(
                    db,
                    positive_encounter=encounter,
                    disease_id=disease_id,
                    package_config=package_config,
                    controls_per_positive=package_config[
                        "image_scheme_negative_controls_per_positive"
                    ].get(disease_id, 0),
                )
    if created:
        db.flush()
    return created

def _encounter_set_report_evidence(encounter: PatientEncounters) -> set[str]:
    evidence: set[str] = set()
    for attachment in encounter.encounter_set_attachments or []:
        metadata = attachment.metadata_json or {}
        report_type = str(metadata.get("remidio_report_type") or attachment.asset_kind or "").lower()
        ocr = metadata.get("ocr") if isinstance(metadata.get("ocr"), dict) else {}
        if "dr" in report_type or isinstance(ocr.get("dr_report"), dict):
            evidence.add("dr")
        if "amd" in report_type or isinstance(ocr.get("amd_report"), dict):
            evidence.add("amd")
        if "glaucoma" in report_type or isinstance(ocr.get("glaucoma_report"), dict):
            evidence.add("glaucoma")
    return evidence

def _image_scheme_policy_applies(policy: str, evidence: set[str]) -> bool:
    if policy == "always":
        return True
    if policy == "never":
        return False
    if policy == "remidio_dr_report_present":
        return "dr" in evidence
    if policy == "remidio_amd_report_present":
        return "amd" in evidence
    if policy == "remidio_glaucoma_report_present":
        return "glaucoma" in evidence
    if policy in {"positive_plus_negative_controls", "wai_or_remidio_positive_plus_negative_controls"}:
        return False
    return False

def _create_negative_control_tasks_for_positive(
    db,
    *,
    positive_encounter: PatientEncounters,
    disease_id: int,
    package_config: dict,
    controls_per_positive: int,
    candidate_encounter_ids: tuple[int, ...] | None = None,
) -> int:
    controls_per_positive = max(0, min(20, int(controls_per_positive or 0)))
    if controls_per_positive <= 0:
        return 0
    config = _active_encounter_set_type_config(positive_encounter)
    if not config:
        return 0
    candidate_query = db.query(PatientEncounters).filter(
        PatientEncounters.id != positive_encounter.id,
        PatientEncounters.is_set_based.is_(True),
        PatientEncounters.encounter_verified_status == "verified",
        PatientEncounters.lab_unit_id == positive_encounter.lab_unit_id,
        PatientEncounters.project_id == positive_encounter.project_id,
        PatientEncounters.upload_profile_id == positive_encounter.upload_profile_id,
    )
    if candidate_encounter_ids is None:
        candidates = (
            candidate_query.order_by(func.random())
            .limit(controls_per_positive * 4)
            .all()
        )
    else:
        candidates = (
            candidate_query.filter(
                PatientEncounters.id.in_(candidate_encounter_ids)
            )
            .order_by(PatientEncounters.id)
            .all()
        )
    created = 0
    selected = 0
    for candidate in candidates:
        if selected >= controls_per_positive:
            break
        candidate_config = _active_encounter_set_type_config(candidate)
        if not candidate_config or candidate_config.encounter_set_type_id != config.encounter_set_type_id:
            continue
        if not _encounter_is_negative_for_disease(db, candidate, disease_id):
            continue
        if _encounter_has_incompatible_runtime_package(
            db,
            candidate_id=candidate.id,
            package_config=package_config,
        ):
            continue
        eligible_images = _eligible_encounter_set_images(db, candidate)
        matching_images = [
            image
            for image in eligible_images
            if image_metadata_matches_rule(
                image.metadata_json,
                package_config["image_scheme_metadata_rules"].get(disease_id),
            )
        ]
        if not matching_images:
            continue
        if _encounter_has_negative_control_tasks(db, candidate.id, disease_id):
            continue
        package = _get_or_create_runtime_package(db, candidate, package_config)
        selected += 1
        if package_config.get("_created"):
            created += 1
            package_config.pop("_created", None)
        for encounter_scheme_id in sorted(set(package_config.get("encounter_scheme_ids", []))):
            scope_config = next(
                scope
                for scope in package_config["scopes"]
                if scope["encounter_grading_scheme_id"] == encounter_scheme_id
            )
            if _get_or_create_package_task(
                db,
                package=package,
                encounter=candidate,
                disease_id=encounter_scheme_id,
                target_level="encounter",
                source="profile_package_negative_control",
                scope=_runtime_scope(package, scope_config),
            ):
                created += 1
        image_disease_ids = (
            {
                scope_disease_id
                for scope in package_config["scopes"]
                for scope_disease_id in scope["image_grading_scheme_ids"]
            }
            if package_config["grading_mode"] == "disease_specific"
            and disease_id == package_config.get("root_scope_disease_id")
            else {disease_id}
        )
        for image in matching_images:
            for image_disease_id in image_disease_ids:
                scope_config = next(
                    scope
                    for scope in package_config["scopes"]
                    if image_disease_id in scope["image_grading_scheme_ids"]
                )
                if _get_or_create_package_task(
                    db,
                    package=package,
                    encounter=candidate,
                    disease_id=image_disease_id,
                    target_level="image",
                    source="profile_package_negative_control",
                    scope=_runtime_scope(package, scope_config),
                    image=image,
                ):
                    created += 1
    return created

def _encounter_has_incompatible_runtime_package(
    db,
    *,
    candidate_id: int,
    package_config: dict,
) -> bool:
    existing = (
        db.query(EncounterSetGradingPackage)
        .filter(
            EncounterSetGradingPackage.patient_encounter_id == candidate_id,
            EncounterSetGradingPackage.code == package_config["code"],
        )
        .first()
    )
    if existing is None:
        return False
    return (
        existing.upload_profile_est_grading_package_id
        != package_config.get("config_id")
    )

def _encounter_has_negative_control_tasks(db, encounter_id: int, disease_id: int) -> bool:
    return db.query(GradingTask.id).outerjoin(
        EncounterSetImage,
        GradingTask.encounter_set_image_id == EncounterSetImage.id,
    ).filter(
        GradingTask.task_source == "profile_package_negative_control",
        GradingTask.disease_id == disease_id,
        or_(
            GradingTask.patient_encounter_id == encounter_id,
            EncounterSetImage.patient_encounter_id == encounter_id,
        ),
    ).first() is not None

def _eligible_encounter_set_images(db, encounter: PatientEncounters) -> list[EncounterSetImage]:
    return [
        image
        for image in (
            db.query(EncounterSetImage)
            .filter(EncounterSetImage.patient_encounter_id == encounter.id)
            .order_by(EncounterSetImage.spatial_position)
            .all()
        )
        if image.asset_kind == "clinical_image"
        and image.creates_task
        and image.visible_to_grader
        and image.is_reviewed
        and not image.is_not_gradable
    ]

def _encounter_is_positive_for_disease(db, encounter: PatientEncounters, disease_id: int) -> bool:
    wai_positive_ids = (encounter.metadata_json or {}).get("wai_positive_disease_ids") or []
    if disease_id in {int(value) for value in wai_positive_ids if str(value).isdigit()}:
        return True
    if encounter.referral_suggestion != "yes":
        return False
    positive_diseases = encounter.referral_positive_diseases_json or []
    if not positive_diseases:
        return False
    disease = db.get(Disease, disease_id)
    return bool(disease and _positive_disease_list_matches(disease, positive_diseases))

def _encounter_is_negative_for_disease(db, encounter: PatientEncounters, disease_id: int) -> bool:
    if encounter.referral_suggestion == "no":
        return True
    if encounter.referral_suggestion != "yes":
        return False
    positive_diseases = encounter.referral_positive_diseases_json or []
    if not positive_diseases:
        return False
    disease = db.get(Disease, disease_id)
    return bool(disease and not _positive_disease_list_matches(disease, positive_diseases))

def _positive_disease_list_matches(disease: Disease, positive_diseases: list[str]) -> bool:
    values = [str(value or "").strip().lower() for value in positive_diseases if str(value or "").strip()]
    linkage = (disease.remidio_ocr_linkage or "none").lower()
    if linkage == "dr":
        return any(value == "dr" or "diabetic retinopathy" in value for value in values)
    if linkage == "amd":
        return any("amd" in value.split() or "macular degeneration" in value for value in values)
    if linkage == "glaucoma":
        return any("glaucoma" in value for value in values)
    disease_name = disease.name.lower()
    return any(value == disease_name or value in disease_name or disease_name in value for value in values)

def _encounter_set_package_configs(db, config: UploadProfileEncounterSetType | None, encounter: PatientEncounters) -> list[dict]:
    if config and config.grading_packages:
        packages = []
        for package in sorted(
            [package for package in config.grading_packages if package.active],
            key=lambda item: (item.display_order, item.name, item.id),
        ):
            packages.append(
                _policy_config(
                    db,
                    package_policy_from_model(package),
                    encounter_set_type=config.encounter_set_type,
                )
            )
        if packages:
            return packages

    if config:
        image_scheme_ids = [scheme.disease_id for scheme in config.image_grading_schemes if scheme.active]
        encounter_scheme_ids = [config.encounter_grading_scheme_id] if config.encounter_grading_scheme_id else []
        if len(encounter_scheme_ids) != 1:
            return []
        policy = EncounterSetPackagePolicyDTO(
            config_id=None,
            name="Default",
            code="default",
            applicability="always",
            grading_mode="unified",
            policy_revision=None,
            root_scope_disease_id=None,
            scopes=(EncounterSetScopePolicyDTO(
                scope_disease_id=None,
                image_grading_scheme_ids=tuple(image_scheme_ids),
                encounter_grading_scheme_id=encounter_scheme_ids[0],
                parent_scope_disease_id=None,
                link_role="unified",
            ),),
            image_scheme_policies={disease_id: "always" for disease_id in image_scheme_ids},
            image_scheme_negative_controls_per_positive={disease_id: 0 for disease_id in image_scheme_ids},
            image_scheme_metadata_rules={},
            source="profile_default",
        )
        return [
            _policy_config(
                db,
                policy,
                encounter_set_type=config.encounter_set_type,
            )
        ]

    target_disease_ids = {
        row[0]
        for row in db.query(PatientEncounterTargetDisease.disease_id)
        .filter(PatientEncounterTargetDisease.patient_encounter_id == encounter.id)
        .all()
    }
    if not target_disease_ids and encounter.disease_id:
        target_disease_ids = {encounter.disease_id}
    # The legacy fallback cannot express multiple independent set anchors.
    # Preserve its previous behavior only when the target is unambiguous.
    if len(target_disease_ids) != 1:
        return []
    encounter_scheme_id = next(iter(target_disease_ids))
    policy = EncounterSetPackagePolicyDTO(
        config_id=None,
        name="Default",
        code="default",
        applicability="always",
        grading_mode="unified",
        policy_revision=None,
        root_scope_disease_id=None,
        scopes=(EncounterSetScopePolicyDTO(
            scope_disease_id=None,
            image_grading_scheme_ids=(),
            encounter_grading_scheme_id=encounter_scheme_id,
            parent_scope_disease_id=None,
            link_role="unified",
        ),),
        image_scheme_policies={},
        image_scheme_negative_controls_per_positive={},
        image_scheme_metadata_rules={},
        source="legacy_target_disease",
    )
    return [_policy_config(db, policy)]

def _policy_config(
    db,
    policy: EncounterSetPackagePolicyDTO,
    *,
    encounter_set_type=None,
) -> dict:
    policy_snapshot = freeze_policy_snapshot(db, policy)
    if encounter_set_type is not None:
        policy_snapshot["encounter_set_type"] = {
            "id": encounter_set_type.id,
            "name": encounter_set_type.name,
            "code": encounter_set_type.code,
        }
    return {
        "config_id": policy.config_id,
        "name": policy.name,
        "code": policy.code,
        "applicability": policy.applicability,
        "grading_mode": policy.grading_mode,
        "policy_revision": policy.policy_revision,
        "root_scope_disease_id": policy.root_scope_disease_id,
        "policy_snapshot": policy_snapshot,
        "encounter_set_type_id": (
            encounter_set_type.id if encounter_set_type is not None else None
        ),
        "scopes": [
            {
                "scope_disease_id": scope.scope_disease_id,
                "image_grading_scheme_ids": list(scope.image_grading_scheme_ids),
                "encounter_grading_scheme_id": scope.encounter_grading_scheme_id,
                "parent_scope_disease_id": scope.parent_scope_disease_id,
                "link_role": scope.link_role,
            }
            for scope in policy.scopes
        ],
        "image_scheme_policies": dict(policy.image_scheme_policies),
        "image_scheme_negative_controls_per_positive": dict(
            policy.image_scheme_negative_controls_per_positive
        ),
        "image_scheme_metadata_rules": dict(policy.image_scheme_metadata_rules),
        "encounter_scheme_ids": [
            scope.encounter_grading_scheme_id for scope in policy.scopes
        ],
        "source": policy.source,
    }

def _get_or_create_runtime_package(db, encounter: PatientEncounters, package_config: dict) -> EncounterSetGradingPackage:
    package = (
        db.query(EncounterSetGradingPackage)
        .filter(
            EncounterSetGradingPackage.patient_encounter_id == encounter.id,
            EncounterSetGradingPackage.code == package_config["code"],
        )
        .first()
    )
    if package:
        if not package.grading_mode:
            package.grading_mode = package_config.get("grading_mode") or "unified"
        _restore_frozen_runtime_config(package, package_config)
        return package
    package = EncounterSetGradingPackage(
        patient_encounter_id=encounter.id,
        upload_profile_est_grading_package_id=package_config["config_id"],
        encounter_set_type_id=package_config.get("encounter_set_type_id"),
        name=package_config["name"],
        code=package_config["code"],
        applicability=package_config["applicability"],
        grading_mode=package_config.get("grading_mode") or "unified",
        root_scope_disease_id=package_config.get("root_scope_disease_id"),
        policy_schema_version=1,
        policy_revision=package_config.get("policy_revision"),
        policy_snapshot_json=package_config.get("policy_snapshot"),
        record_origin="native",
        state="pending",
        metadata_json={"source": package_config["source"], "grading_mode": package_config.get("grading_mode") or "unified"},
    )
    db.add(package)
    db.flush()
    _ensure_runtime_scopes(db, package, package_config)
    package_config["_created"] = True
    return package

def _restore_frozen_runtime_config(package, package_config: dict) -> None:
    """Make repeat task creation use the package snapshot, never current policy."""
    snapshot_package = (package.policy_snapshot_json or {}).get("package") or {}
    if snapshot_package:
        for key in (
            "applicability",
            "grading_mode",
            "root_scope_disease_id",
            "image_scheme_policies",
            "image_scheme_negative_controls_per_positive",
            "image_scheme_metadata_rules",
            "source",
        ):
            if key in snapshot_package:
                package_config[key] = snapshot_package[key]
        for key in (
            "image_scheme_policies",
            "image_scheme_negative_controls_per_positive",
            "image_scheme_metadata_rules",
        ):
            package_config[key] = {
                int(disease_id): value
                for disease_id, value in (package_config.get(key) or {}).items()
            }
    package_config["scopes"] = [
        dict(scope.scope_snapshot_json or {
            "scope_disease_id": scope.scope_disease_id,
            "image_grading_scheme_ids": (
                [scope.image_grading_scheme_id]
                if scope.image_grading_scheme_id is not None
                else []
            ),
            "encounter_grading_scheme_id": scope.encounter_grading_scheme_id,
            "parent_scope_disease_id": scope.parent_scope_disease_id,
            "link_role": scope.link_role,
        })
        for scope in package.scopes
    ]
    package_config["encounter_scheme_ids"] = [
        scope["encounter_grading_scheme_id"] for scope in package_config["scopes"]
    ]

def _ensure_runtime_scopes(db, package, package_config: dict) -> None:
    scopes_by_disease_id = {scope.scope_disease_id: scope for scope in package.scopes}
    for index, scope_config in enumerate(package_config["scopes"]):
        scope_disease_id = scope_config["scope_disease_id"]
        scope = scopes_by_disease_id.get(scope_disease_id)
        if scope is None:
            image_ids = scope_config["image_grading_scheme_ids"]
            scope = EncounterSetGradingScope(
                package=package,
                scope_disease_id=scope_disease_id,
                image_grading_scheme_id=image_ids[0] if len(image_ids) == 1 else None,
                encounter_grading_scheme_id=scope_config["encounter_grading_scheme_id"],
                parent_scope_disease_id=scope_config["parent_scope_disease_id"],
                link_role=scope_config["link_role"],
                state="pending",
                display_order=index,
                scope_snapshot_json=dict(scope_config),
            )
            db.add(scope)
            db.flush()
            scopes_by_disease_id[scope_disease_id] = scope

def _runtime_scope(
    package: EncounterSetGradingPackage, scope_config: dict
) -> EncounterSetGradingScope:
    scope_disease_id = scope_config["scope_disease_id"]
    return next(
        scope
        for scope in package.scopes
        if scope.scope_disease_id == scope_disease_id
    )

def _get_or_create_package_task(
    db,
    *,
    package: EncounterSetGradingPackage,
    encounter: PatientEncounters,
    disease_id: int,
    target_level: str,
    source: str,
    scope: EncounterSetGradingScope,
    image: EncounterSetImage | None = None,
    adopt_unscoped_task_ids: frozenset[int] | None = None,
) -> bool:
    filters = [
        GradingTask.disease_id == disease_id,
        GradingTask.grading_target_level == target_level,
    ]
    if target_level == "image":
        filters.append(GradingTask.encounter_set_image_id == image.id)
    else:
        filters.append(GradingTask.patient_encounter_id == encounter.id)
    existing = (
        db.query(GradingTask)
        .filter(
            *filters,
            GradingTask.encounter_set_package_id == package.id,
        )
        .first()
    )
    if existing:
        if existing.encounter_set_scope_id is None:
            existing.encounter_set_scope_id = scope.id
        return False

    # Compatibility: adopt one historical task only when it has never belonged
    # to any runtime package. A task owned by another package is never reused.
    unscoped_query = db.query(GradingTask).filter(
        *filters,
        GradingTask.encounter_set_package_id.is_(None),
    )
    if adopt_unscoped_task_ids is not None:
        if not adopt_unscoped_task_ids:
            unscoped_query = None
        else:
            unscoped_query = unscoped_query.filter(
                GradingTask.id.in_(adopt_unscoped_task_ids)
            )
    unscoped = unscoped_query.first() if unscoped_query is not None else None
    if unscoped:
        unscoped.encounter_set_package_id = package.id
        unscoped.encounter_set_scope_id = scope.id
        unscoped.grading_target_level = target_level
        unscoped.task_source = source
        if unscoped.state == "ai_pending":
            unscoped.state = "pending"
        if unscoped.source_upload_profile_id is None:
            unscoped.source_upload_profile_id = encounter.upload_profile_id
        return False

    task = GradingTask(
        encounter_set_package_id=package.id,
        encounter_set_scope_id=scope.id,
        disease_id=disease_id,
        lab_unit_id=encounter.lab_unit_id,
        source_upload_profile_id=encounter.upload_profile_id,
        state="pending",
        grading_target_level=target_level,
        task_source=source,
    )
    if target_level == "image":
        task.encounter_set_image_id = image.id
    else:
        task.patient_encounter_id = encounter.id
    db.add(task)
    return True
