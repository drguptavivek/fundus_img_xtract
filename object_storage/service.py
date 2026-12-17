"""Domain service layer for global & project-scoped cloud object storage."""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth.utils import utcnow
from encounter_sets.models import EncounterSetAttachment
from models import (
    AMDReport,
    DiabeticRetinopathyReport,
    DirectImageUpload,
    EncounterFile,
    EncounterFilePDF,
    EncounterSetImage,
    GlaucomaReport,
    PatientEncounters,
    Project,
    S3Config,
    S3SyncStatus,
)
from utils.log_sanitize import sanitize_log_value

from .client import invalidate_client_cache, probe_connection
from .dto import ConnectionProbeResultDTO, ProjectStorageBindingDTO, StorageConfigDTO
from .encryption import decrypt_storage_secret, encrypt_storage_secret, generate_signing_pepper
from .exceptions import StorageConfigError, StorageNotFoundError, StorageValidationError
from .models import ProjectStorageConfig, ProjectStorageConfigEvent
from .resolver import get_default_global_config, invalidate_origin_cache
from .validation import (
    validate_addressing_style,
    validate_bucket_name,
    validate_endpoint_url,
    validate_key_prefix,
    validate_provider,
    validate_provider_account_id,
    validate_region,
    validate_scope,
)

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("security.audit")

_UNSET = object()

_DIRECT_MEDIA_MODELS = (
    ("encounter_set_image", EncounterSetImage),
    ("encounter_set_attachment", EncounterSetAttachment),
    ("direct_upload", DirectImageUpload),
    ("encounter_file", EncounterFile),
    ("encounter_file_pdf", EncounterFilePDF),
)
_REPORT_MEDIA_MODELS = (
    ("dr_report", DiabeticRetinopathyReport),
    ("glaucoma_report", GlaucomaReport),
    ("amd_report", AMDReport),
)
_ALL_MEDIA_MODELS = _DIRECT_MEDIA_MODELS + _REPORT_MEDIA_MODELS


def count_objects_breakdown_for_config(db: Session, s3_config_id: int) -> dict[str, int]:
    """Count all cloud-pinned rows referencing ``s3_config_id`` across all 8 models."""
    counts: dict[str, int] = {}
    for label, model in _ALL_MEDIA_MODELS:
        total = (
            db.execute(select(func.count()).select_from(model).where(model.s3_config_id == s3_config_id)).scalar()
            or 0
        )
        counts[label] = int(total)
    return counts


def count_objects_for_config(db: Session, s3_config_id: int) -> int:
    return sum(count_objects_breakdown_for_config(db, s3_config_id).values())


def count_project_objects_by_config(db: Session, project_id: int) -> dict[int, int]:
    """Return ``{s3_config_id: object_count}`` for all objects belonging to ``project_id``."""
    totals: dict[int, int] = {}
    for _label, model in _DIRECT_MEDIA_MODELS:
        rows = db.execute(
            select(model.s3_config_id, func.count())
            .where(model.project_id == project_id, model.s3_config_id.is_not(None))
            .group_by(model.s3_config_id)
        ).all()
        for cfg_id, cnt in rows:
            totals[int(cfg_id)] = totals.get(int(cfg_id), 0) + int(cnt)

    for _label, report_model in _REPORT_MEDIA_MODELS:
        rows = db.execute(
            select(report_model.s3_config_id, func.count())
            .join(PatientEncounters, report_model.patient_encounter_id == PatientEncounters.id)
            .where(PatientEncounters.project_id == project_id, report_model.s3_config_id.is_not(None))
            .group_by(report_model.s3_config_id)
        ).all()
        for cfg_id, cnt in rows:
            totals[int(cfg_id)] = totals.get(int(cfg_id), 0) + int(cnt)
    return totals


def _to_config_dto(db: Session, config: S3Config, *, include_counts: bool = True) -> StorageConfigDTO:
    obj_count = count_objects_for_config(db, config.id) if include_counts else 0
    return StorageConfigDTO(
        id=config.id,
        scope=config.scope,
        project_id=config.project_id,
        provider=config.provider,
        name=config.name,
        bucket_name=config.bucket_name,
        region=config.region,
        endpoint_url=config.endpoint_url,
        key_prefix=config.key_prefix,
        provider_account_id=config.provider_account_id,
        addressing_style=config.addressing_style,
        is_default_global=bool(config.is_default_global),
        is_active=bool(config.is_active),
        is_readable=bool(config.is_readable),
        allow_pinned_overwrites=bool(config.allow_pinned_overwrites),
        is_archived=bool(config.is_archived),
        credentials_version=int(config.credentials_version or 1),
        created_at=config.created_at,
        updated_at=config.updated_at,
        object_count=obj_count,
        identity_locked=obj_count > 0,
    )


def list_storage_configs(
    db: Session,
    *,
    scope: str | None = None,
    project_id: int | None = None,
    include_archived: bool = False,
) -> list[StorageConfigDTO]:
    stmt = select(S3Config)
    if scope is not None:
        stmt = stmt.where(S3Config.scope == validate_scope(scope))
    if project_id is not None:
        stmt = stmt.where(S3Config.project_id == project_id)
    if not include_archived:
        stmt = stmt.where(S3Config.is_archived.is_(False))
    stmt = stmt.order_by(S3Config.scope.asc(), S3Config.is_default_global.desc(), S3Config.name.asc())
    configs = db.execute(stmt).scalars().all()
    return [_to_config_dto(db, cfg, include_counts=True) for cfg in configs]


def get_storage_config(db: Session, config_id: int) -> StorageConfigDTO:
    config = db.get(S3Config, config_id)
    if config is None:
        raise StorageNotFoundError(f"Storage configuration id={config_id} not found.")
    return _to_config_dto(db, config, include_counts=True)


def create_storage_config(
    db: Session,
    *,
    actor_user_id: int,
    scope: str,
    name: str,
    provider: str,
    bucket_name: str,
    region: str,
    access_key: str,
    secret_key: str,
    project_id: int | None = None,
    endpoint_url: str | None = None,
    provider_account_id: str | None = None,
    key_prefix: str = "eyeimgmgr",
    addressing_style: str = "auto",
    is_active: bool = True,
    set_default_global: bool = False,
    resolve_dns: bool = False,
) -> StorageConfigDTO:
    clean_scope = validate_scope(scope)
    clean_name = (name or "").strip()
    if not clean_name or len(clean_name) > 100:
        raise StorageValidationError("Configuration name must be 1-100 characters.")

    if clean_scope == "project":
        if project_id is None:
            raise StorageValidationError("Project-scoped storage configuration requires project_id.")
        if db.get(Project, project_id) is None:
            raise StorageNotFoundError(f"Project id={project_id} not found.")
        if set_default_global:
            raise StorageValidationError("Only global storage configurations can be set as the default global store.")
    else:
        project_id = None

    clean_provider = validate_provider(provider)
    clean_bucket = validate_bucket_name(bucket_name, provider=clean_provider)
    clean_region = validate_region(region, provider=clean_provider)
    clean_acct = validate_provider_account_id(provider_account_id)
    clean_endpoint = validate_endpoint_url(
        endpoint_url,
        provider=clean_provider,
        provider_account_id=clean_acct,
        resolve_dns=resolve_dns,
    )
    clean_prefix = validate_key_prefix(key_prefix)
    clean_style = validate_addressing_style(addressing_style)

    clean_ak = (access_key or "").strip()
    clean_sk = (secret_key or "").strip()
    if not clean_ak or not clean_sk:
        raise StorageValidationError("Both access_key and secret_key are required.")

    if set_default_global and not is_active:
        raise StorageValidationError("Default global storage configuration must be active.")

    # Two-statement update inside transaction to avoid partial unique index conflict
    if set_default_global:
        db.execute(
            update(S3Config)
            .where(S3Config.scope == "global", S3Config.is_default_global.is_(True))
            .values(is_default_global=False)
        )
        db.flush()

    config = S3Config(
        scope=clean_scope,
        project_id=project_id,
        hospital_id=None,
        provider=clean_provider,
        name=clean_name,
        bucket_name=clean_bucket,
        region=clean_region,
        endpoint_url=clean_endpoint,
        key_prefix=clean_prefix,
        provider_account_id=clean_acct,
        addressing_style=clean_style,
        access_key_encrypted=encrypt_storage_secret(clean_ak, purpose="access_key"),
        secret_key_encrypted=encrypt_storage_secret(clean_sk, purpose="secret_key"),
        credentials_version=1,
        url_signing_pepper=encrypt_storage_secret(generate_signing_pepper(), purpose="url_signing_pepper"),
        fallback_policy="always",
        cleanup_local_after_s3=False,
        is_default_global=bool(set_default_global),
        is_active=bool(is_active),
        is_readable=True,
        allow_pinned_overwrites=True,
        is_archived=False,
        created_by_id=actor_user_id,
    )
    db.add(config)
    try:
        db.flush()
    except IntegrityError as exc:
        raise StorageConfigError(
            f"A storage configuration named '{clean_name}' already exists in this scope."
        ) from exc

    invalidate_client_cache(config.id)
    invalidate_origin_cache()
    audit_logger.info(
        "OBJECT_STORAGE_CONFIG_CREATED config_id=%s scope=%s project_id=%s provider=%s bucket=%s default_global=%s actor=%s",
        config.id,
        clean_scope,
        project_id,
        clean_provider,
        sanitize_log_value(clean_bucket),
        bool(set_default_global),
        actor_user_id,
    )
    return _to_config_dto(db, config, include_counts=False)


def update_storage_config(
    db: Session,
    config_id: int,
    *,
    actor_user_id: int,
    name: Any = _UNSET,
    provider: Any = _UNSET,
    bucket_name: Any = _UNSET,
    region: Any = _UNSET,
    endpoint_url: Any = _UNSET,
    provider_account_id: Any = _UNSET,
    key_prefix: Any = _UNSET,
    addressing_style: Any = _UNSET,
    access_key: Any = _UNSET,
    secret_key: Any = _UNSET,
    is_active: Any = _UNSET,
    is_readable: Any = _UNSET,
    allow_pinned_overwrites: Any = _UNSET,
    resolve_dns: bool = False,
) -> StorageConfigDTO:
    config = db.get(S3Config, config_id)
    if config is None:
        raise StorageNotFoundError(f"Storage configuration id={config_id} not found.")
    if config.is_archived:
        raise StorageConfigError("Archived storage configurations cannot be edited.")

    obj_count = count_objects_for_config(db, config.id)
    identity_locked = obj_count > 0

    if name is not _UNSET:
        clean_name = (name or "").strip()
        if not clean_name or len(clean_name) > 100:
            raise StorageValidationError("Configuration name must be 1-100 characters.")
        config.name = clean_name

    # Compute candidate identity fields and enforce immutability if referenced (INV-3)
    target_provider = config.provider if provider is _UNSET else validate_provider(provider)
    target_bucket = config.bucket_name if bucket_name is _UNSET else validate_bucket_name(bucket_name, provider=target_provider)
    target_acct = config.provider_account_id if provider_account_id is _UNSET else validate_provider_account_id(provider_account_id)
    target_prefix = config.key_prefix if key_prefix is _UNSET else validate_key_prefix(key_prefix)
    if endpoint_url is _UNSET and provider is _UNSET and provider_account_id is _UNSET:
        target_endpoint = config.endpoint_url
    else:
        raw_ep = config.endpoint_url if endpoint_url is _UNSET else endpoint_url
        target_endpoint = validate_endpoint_url(
            raw_ep,
            provider=target_provider,
            provider_account_id=target_acct,
            resolve_dns=resolve_dns,
        )

    identity_changed = (
        target_provider != config.provider
        or target_bucket != config.bucket_name
        or target_endpoint != config.endpoint_url
        or target_prefix != config.key_prefix
    )
    if identity_locked and identity_changed:
        raise StorageConfigError(
            f"Storage identity (provider, bucket_name, endpoint_url, key_prefix) is immutable because "
            f"{obj_count} object(s) already reference config id={config.id}. Create a new config instead."
        )

    config.provider = target_provider
    config.bucket_name = target_bucket
    config.provider_account_id = target_acct
    config.endpoint_url = target_endpoint
    config.key_prefix = target_prefix

    if region is not _UNSET:
        config.region = validate_region(region, provider=target_provider)
    if addressing_style is not _UNSET:
        config.addressing_style = validate_addressing_style(addressing_style)

    creds_changed = False
    if access_key is not _UNSET and (access_key or "").strip():
        config.access_key_encrypted = encrypt_storage_secret(access_key.strip(), purpose="access_key")
        creds_changed = True
    if secret_key is not _UNSET and (secret_key or "").strip():
        config.secret_key_encrypted = encrypt_storage_secret(secret_key.strip(), purpose="secret_key")
        creds_changed = True
    if creds_changed:
        config.credentials_version = int(config.credentials_version or 1) + 1

    if is_active is not _UNSET:
        new_active = bool(is_active)
        if not new_active and config.is_default_global:
            raise StorageConfigError(
                "Cannot deactivate the default global storage configuration. Set another default global config first."
            )
        config.is_active = new_active
    if is_readable is not _UNSET:
        config.is_readable = bool(is_readable)
    if allow_pinned_overwrites is not _UNSET:
        config.allow_pinned_overwrites = bool(allow_pinned_overwrites)

    try:
        db.flush()
    except IntegrityError as exc:
        raise StorageConfigError(f"Duplicate configuration name '{config.name}' in this scope.") from exc

    invalidate_client_cache(config.id)
    invalidate_origin_cache()
    audit_logger.info(
        "OBJECT_STORAGE_CONFIG_UPDATED config_id=%s creds_rotated=%s is_active=%s is_readable=%s actor=%s",
        config.id,
        creds_changed,
        config.is_active,
        config.is_readable,
        actor_user_id,
    )
    return _to_config_dto(db, config, include_counts=True)


def set_default_global_config(db: Session, config_id: int, *, actor_user_id: int) -> StorageConfigDTO:
    """Atomically promote one active Global config to be the sole default global store."""
    config = db.get(S3Config, config_id)
    if config is None:
        raise StorageNotFoundError(f"Storage configuration id={config_id} not found.")
    if config.scope != "global":
        raise StorageConfigError("Only global storage configurations can be set as the default global store.")
    if config.is_archived or not config.is_active:
        raise StorageConfigError("Default global storage configuration must be active and not archived.")

    # Two separate statements in one transaction prevent partial unique index violation
    db.execute(
        update(S3Config)
        .where(S3Config.scope == "global", S3Config.is_default_global.is_(True), S3Config.id != config.id)
        .values(is_default_global=False)
    )
    db.flush()
    config.is_default_global = True
    db.flush()

    invalidate_origin_cache()
    audit_logger.info(
        "OBJECT_STORAGE_DEFAULT_GLOBAL_SET config_id=%s bucket=%s actor=%s",
        config.id,
        sanitize_log_value(config.bucket_name),
        actor_user_id,
    )
    return _to_config_dto(db, config, include_counts=True)


def toggle_config_active(db: Session, config_id: int, *, is_active: bool, actor_user_id: int) -> StorageConfigDTO:
    return update_storage_config(db, config_id, actor_user_id=actor_user_id, is_active=is_active)


def archive_storage_config(db: Session, config_id: int, *, actor_user_id: int) -> StorageConfigDTO:
    """Archive a storage config while preserving ``is_readable`` if historical objects exist."""
    config = db.get(S3Config, config_id)
    if config is None:
        raise StorageNotFoundError(f"Storage configuration id={config_id} not found.")
    if config.is_default_global:
        raise StorageConfigError("Cannot archive the active default global storage configuration.")
    active_bindings = (
        db.execute(
            select(func.count()).select_from(ProjectStorageConfig).where(ProjectStorageConfig.s3_config_id == config.id)
        ).scalar()
        or 0
    )
    if active_bindings > 0:
        raise StorageConfigError(
            f"Cannot archive config id={config.id}: {active_bindings} project(s) currently bind it. "
            "Rebind those projects first."
        )

    obj_count = count_objects_for_config(db, config.id)
    config.is_active = False
    config.is_archived = True
    config.allow_pinned_overwrites = False
    # INV-3: keep readable when historical objects still live in this bucket
    if obj_count > 0:
        config.is_readable = True
    db.flush()

    invalidate_client_cache(config.id)
    invalidate_origin_cache()
    audit_logger.info(
        "OBJECT_STORAGE_CONFIG_ARCHIVED config_id=%s referenced_objects=%s is_readable=%s actor=%s",
        config.id,
        obj_count,
        config.is_readable,
        actor_user_id,
    )
    return _to_config_dto(db, config, include_counts=True)


def test_saved_config_connection(
    db: Session,
    config_id: int,
    *,
    resolve_dns: bool = True,
) -> ConnectionProbeResultDTO:
    config = db.get(S3Config, config_id)
    if config is None:
        raise StorageNotFoundError(f"Storage configuration id={config_id} not found.")
    access_key = decrypt_storage_secret(
        config.access_key_encrypted,
        purpose="access_key",
        legacy_hospital_id=config.hospital_id,
    )
    secret_key = decrypt_storage_secret(
        config.secret_key_encrypted,
        purpose="secret_key",
        legacy_hospital_id=config.hospital_id,
    )
    return probe_connection(
        provider=config.provider,
        bucket_name=config.bucket_name,
        region=config.region,
        access_key=access_key,
        secret_key=secret_key,
        endpoint_url=config.endpoint_url,
        provider_account_id=config.provider_account_id,
        addressing_style=config.addressing_style,
        key_prefix=config.key_prefix,
        resolve_dns=resolve_dns,
    )


def get_project_storage_binding(db: Session, project_id: int) -> ProjectStorageBindingDTO:
    if db.get(Project, project_id) is None:
        raise StorageNotFoundError(f"Project id={project_id} not found.")
    binding = db.execute(
        select(ProjectStorageConfig).where(ProjectStorageConfig.project_id == project_id)
    ).scalar_one_or_none()
    default_global = get_default_global_config(db)
    counts_by_config = count_project_objects_by_config(db, project_id)

    if binding is not None and binding.s3_config_id is not None:
        bound_cfg = db.get(S3Config, binding.s3_config_id)
        bound_dto = _to_config_dto(db, bound_cfg, include_counts=False) if bound_cfg else None
        mode = "project_specific" if (bound_cfg and bound_cfg.scope == "project") else "selected_global"
        effective_dto = bound_dto if (bound_cfg and bound_cfg.is_active and not bound_cfg.is_archived) else None
        return ProjectStorageBindingDTO(
            project_id=project_id,
            mode=mode,
            bound_config=bound_dto,
            effective_config=effective_dto,
            effective_from=binding.effective_from,
            object_counts_by_config=counts_by_config,
        )

    default_dto = _to_config_dto(db, default_global, include_counts=False) if default_global else None
    return ProjectStorageBindingDTO(
        project_id=project_id,
        mode="default_global" if default_dto else "unconfigured",
        bound_config=None,
        effective_config=default_dto,
        effective_from=binding.effective_from if binding else None,
        object_counts_by_config=counts_by_config,
    )


def list_project_storage_events(db: Session, project_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
    rows = db.execute(
        select(ProjectStorageConfigEvent)
        .where(ProjectStorageConfigEvent.project_id == project_id)
        .order_by(ProjectStorageConfigEvent.changed_at.desc(), ProjectStorageConfigEvent.id.desc())
        .limit(limit)
    ).scalars().all()
    cfg_ids = {r.previous_s3_config_id for r in rows if r.previous_s3_config_id} | {
        r.new_s3_config_id for r in rows if r.new_s3_config_id
    }
    cfg_names = (
        dict(db.execute(select(S3Config.id, S3Config.name).where(S3Config.id.in_(cfg_ids))).all())
        if cfg_ids
        else {}
    )
    return [
        {
            "id": r.id,
            "previous_s3_config_id": r.previous_s3_config_id,
            "previous_s3_config_name": cfg_names.get(r.previous_s3_config_id) if r.previous_s3_config_id else "Default Global",
            "new_s3_config_id": r.new_s3_config_id,
            "new_s3_config_name": cfg_names.get(r.new_s3_config_id) if r.new_s3_config_id else "Default Global",
            "changed_by_id": r.changed_by_id,
            "changed_at": r.changed_at.isoformat() if r.changed_at else None,
            "reason": r.reason,
        }
        for r in rows
    ]


def set_project_storage_binding(
    db: Session,
    *,
    project_id: int,
    s3_config_id: int | None,
    actor_user_id: int,
    reason: str | None = None,
) -> ProjectStorageBindingDTO:
    """Set or reset a project's forward-only cloud storage binding and log an audit event."""
    if db.get(Project, project_id) is None:
        raise StorageNotFoundError(f"Project id={project_id} not found.")

    if s3_config_id is not None:
        target = db.get(S3Config, s3_config_id)
        if target is None:
            raise StorageNotFoundError(f"Storage configuration id={s3_config_id} not found.")
        if target.is_archived or not target.is_active:
            raise StorageConfigError("Project can only bind to an active, non-archived storage configuration.")
        if target.scope == "project" and target.project_id != project_id:
            raise StorageConfigError(
                f"Storage configuration id={target.id} belongs to project {target.project_id}, not project {project_id}."
            )

    now = utcnow()
    binding = db.execute(
        select(ProjectStorageConfig).where(ProjectStorageConfig.project_id == project_id)
    ).scalar_one_or_none()
    previous_id = binding.s3_config_id if binding else None

    if binding is None:
        binding = ProjectStorageConfig(
            project_id=project_id,
            s3_config_id=s3_config_id,
            effective_from=now,
            updated_by_id=actor_user_id,
        )
        db.add(binding)
    else:
        binding.s3_config_id = s3_config_id
        binding.effective_from = now
        binding.updated_by_id = actor_user_id

    if previous_id != s3_config_id or binding.id is None:
        db.add(
            ProjectStorageConfigEvent(
                project_id=project_id,
                previous_s3_config_id=previous_id,
                new_s3_config_id=s3_config_id,
                changed_by_id=actor_user_id,
                changed_at=now,
                reason=(reason or "").strip()[:255] or None,
            )
        )
    db.flush()

    audit_logger.info(
        "OBJECT_STORAGE_PROJECT_BINDING_CHANGED project_id=%s previous_config_id=%s new_config_id=%s actor=%s",
        project_id,
        previous_id,
        s3_config_id,
        actor_user_id,
    )
    return get_project_storage_binding(db, project_id)


def project_storage_panel_context(db: Session, project_id: int) -> dict[str, Any]:
    """Template/API context for the Project Admin Cloud Storage panel."""
    binding = get_project_storage_binding(db, project_id)
    global_configs = list_storage_configs(db, scope="global", include_archived=False)
    project_configs = list_storage_configs(db, scope="project", project_id=project_id, include_archived=False)
    config_lookup = {cfg.id: cfg for cfg in (*global_configs, *project_configs)}
    # Also resolve names for any archived/foreign configs holding historical project objects
    missing_ids = [cid for cid in binding.object_counts_by_config if cid not in config_lookup]
    if missing_ids:
        for cfg in db.execute(select(S3Config).where(S3Config.id.in_(missing_ids))).scalars().all():
            config_lookup[cfg.id] = _to_config_dto(db, cfg, include_counts=False)
    historical_breakdown = [
        {
            "s3_config_id": cid,
            "name": config_lookup[cid].name if cid in config_lookup else f"Config #{cid}",
            "provider": config_lookup[cid].provider if cid in config_lookup else "unknown",
            "bucket_name": config_lookup[cid].bucket_name if cid in config_lookup else "-",
            "scope": config_lookup[cid].scope if cid in config_lookup else "-",
            "object_count": count,
        }
        for cid, count in sorted(binding.object_counts_by_config.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {
        "project_storage_binding": binding,
        "global_storage_configs": global_configs,
        "project_storage_configs": project_configs,
        "project_storage_history": list_project_storage_events(db, project_id, limit=10),
        "project_storage_breakdown": historical_breakdown,
    }


def get_sync_stats(
    db: Session,
    *,
    s3_config_id: int | None = None,
    project_id: int | None = None,
) -> dict[str, Any]:
    """Aggregate sync outbox statistics grouped by status, config, project, and file_type."""
    base = select(S3SyncStatus.status, func.count()).group_by(S3SyncStatus.status)
    if s3_config_id is not None:
        base = base.where(S3SyncStatus.s3_config_id == s3_config_id)
    if project_id is not None:
        base = base.where(S3SyncStatus.project_id == project_id)
    totals = {"pending": 0, "in_progress": 0, "success": 0, "failed": 0}
    for st, cnt in db.execute(base).all():
        if st in totals:
            totals[st] = int(cnt)

    by_config_rows = db.execute(
        select(S3SyncStatus.s3_config_id, S3SyncStatus.status, func.count()).group_by(
            S3SyncStatus.s3_config_id, S3SyncStatus.status
        )
    ).all()
    by_config: dict[int | None, dict[str, int]] = {}
    for cid, st, cnt in by_config_rows:
        bucket = by_config.setdefault(cid, {"pending": 0, "in_progress": 0, "success": 0, "failed": 0})
        if st in bucket:
            bucket[st] = int(cnt)

    by_type_rows = db.execute(
        select(S3SyncStatus.file_type, S3SyncStatus.status, func.count()).group_by(
            S3SyncStatus.file_type, S3SyncStatus.status
        )
    ).all()
    by_file_type: dict[str, dict[str, int]] = {}
    for ftype, st, cnt in by_type_rows:
        bucket = by_file_type.setdefault(ftype, {"pending": 0, "in_progress": 0, "success": 0, "failed": 0})
        if st in bucket:
            bucket[st] = int(cnt)

    return {
        "totals": totals,
        "total_items": sum(totals.values()),
        "by_config": {str(k) if k is not None else "unassigned": v for k, v in by_config.items()},
        "by_file_type": by_file_type,
    }


def list_sync_items(
    db: Session,
    *,
    s3_config_id: int | None = None,
    project_id: int | None = None,
    status: str | None = None,
    operation: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    stmt = select(S3SyncStatus)
    count_stmt = select(func.count()).select_from(S3SyncStatus)
    if s3_config_id is not None:
        stmt = stmt.where(S3SyncStatus.s3_config_id == s3_config_id)
        count_stmt = count_stmt.where(S3SyncStatus.s3_config_id == s3_config_id)
    if project_id is not None:
        stmt = stmt.where(S3SyncStatus.project_id == project_id)
        count_stmt = count_stmt.where(S3SyncStatus.project_id == project_id)
    if status:
        stmt = stmt.where(S3SyncStatus.status == status)
        count_stmt = count_stmt.where(S3SyncStatus.status == status)
    if operation:
        stmt = stmt.where(S3SyncStatus.operation == operation)
        count_stmt = count_stmt.where(S3SyncStatus.operation == operation)

    total = int(db.execute(count_stmt).scalar() or 0)
    clamped_limit = max(1, min(int(limit), 500))
    clamped_offset = max(0, int(offset))
    rows = db.execute(
        stmt.order_by(S3SyncStatus.updated_at.desc(), S3SyncStatus.id.desc())
        .limit(clamped_limit)
        .offset(clamped_offset)
    ).scalars().all()
    return {
        "total": total,
        "limit": clamped_limit,
        "offset": clamped_offset,
        "items": [
            {
                "id": r.id,
                "file_type": r.file_type,
                "file_id": r.file_id,
                "variant": r.variant,
                "operation": r.operation,
                "target_generation": r.target_generation,
                "s3_config_id": r.s3_config_id,
                "project_id": r.project_id,
                "object_key": r.object_key,
                "status": r.status,
                "attempt_count": r.attempt_count,
                "last_error": r.last_error,
                "last_attempt_at": r.last_attempt_at.isoformat() if r.last_attempt_at else None,
                "synced_at": r.synced_at.isoformat() if r.synced_at else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in rows
        ],
    }


def reset_sync_item_for_retry(db: Session, sync_id: int) -> S3SyncStatus:
    item = db.execute(
        select(S3SyncStatus).where(S3SyncStatus.id == sync_id).with_for_update()
    ).scalar_one_or_none()
    if item is None:
        raise StorageNotFoundError(f"Sync item id={sync_id} not found.")
    if item.status != "failed":
        raise StorageConfigError(f"Only failed sync items can be retried (current status: {item.status}).")
    item.status = "pending"
    item.last_error = None
    db.flush()
    return item


def reset_failed_syncs_for_retry(
    db: Session,
    *,
    s3_config_id: int | None = None,
    project_id: int | None = None,
) -> list[int]:
    stmt = select(S3SyncStatus).where(S3SyncStatus.status == "failed")
    if s3_config_id is not None:
        stmt = stmt.where(S3SyncStatus.s3_config_id == s3_config_id)
    if project_id is not None:
        stmt = stmt.where(S3SyncStatus.project_id == project_id)
    rows = db.execute(stmt).scalars().all()
    ids: list[int] = []
    for item in rows:
        item.status = "pending"
        item.last_error = None
        ids.append(item.id)
    db.flush()
    return ids
