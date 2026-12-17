"""Storage scoping resolver, INV-2 effective-object policy, and CSP origin cache."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import S3Config

from .client import extract_storage_origin
from .dto import EffectiveObjectDTO
from .exceptions import StorageConfigError, StorageInactiveBindingError
from .models import ProjectStorageConfig
from .validation import validate_object_key

_ORIGINS_CACHE_LOCK = threading.Lock()
_ORIGINS_CACHE: tuple[float, tuple[str, ...]] = (0.0, ())
_ORIGINS_TTL_SECONDS = 60.0


def invalidate_origin_cache() -> None:
    """Clear the cached list of readable cloud storage CSP origins."""
    global _ORIGINS_CACHE
    with _ORIGINS_CACHE_LOCK:
        _ORIGINS_CACHE = (0.0, ())


def get_default_global_config(db: Session) -> S3Config | None:
    """Return the active default Global ``S3Config``, or ``None`` if not configured."""
    return db.execute(
        select(S3Config).where(
            S3Config.scope == "global",
            S3Config.is_default_global.is_(True),
            S3Config.is_active.is_(True),
            S3Config.is_archived.is_(False),
        )
    ).scalar_one_or_none()


def resolve_write_config(
    db: Session,
    *,
    project_id: int | None = None,
    existing_s3_config_id: int | None = None,
) -> S3Config | None:
    """Resolve the target ``S3Config`` for a write/overwrite operation.

    Rules:
    1. If ``existing_s3_config_id`` is set (overwrite/refresh/edit of an already-pinned
       row): keep all variants of the row in its pinned ``S3Config``. Allows overwrites
       if ``is_active`` OR (``allow_pinned_overwrites`` and not ``is_archived``). Raises
       ``StorageConfigError`` rather than silently writing to a different bucket.
    2. Else if ``project_id`` has an explicit ``ProjectStorageConfig`` with non-null
       ``s3_config_id``: return that config if active & not archived; otherwise raise
       ``StorageInactiveBindingError`` (INV-5: NEVER silently fall back to Global Default).
    3. Else: return the active default Global config (or ``None`` if none exists yet).
    """
    if existing_s3_config_id is not None:
        pinned = db.get(S3Config, existing_s3_config_id)
        if pinned is None or pinned.is_archived:
            raise StorageConfigError(
                f"Pinned storage config id={existing_s3_config_id} is archived or missing; "
                "cannot silently write variant to a different bucket."
            )
        if not pinned.is_active and not getattr(pinned, "allow_pinned_overwrites", True):
            raise StorageConfigError(
                f"Pinned storage config id={existing_s3_config_id} does not allow overwrites."
            )
        return pinned

    if project_id is not None:
        binding = db.execute(
            select(ProjectStorageConfig).where(ProjectStorageConfig.project_id == project_id)
        ).scalar_one_or_none()
        if binding is not None and binding.s3_config_id is not None:
            bound = db.get(S3Config, binding.s3_config_id)
            if bound is None or bound.is_archived or not bound.is_active:
                raise StorageInactiveBindingError(
                    f"Project {project_id} is explicitly bound to inactive/archived storage config "
                    f"id={binding.s3_config_id}; refusing to silently fall back to global default."
                )
            if bound.scope == "project" and bound.project_id != project_id:
                raise StorageConfigError(
                    f"Storage config id={bound.id} belongs to project {bound.project_id}, not {project_id}."
                )
            return bound

    return get_default_global_config(db)


def resolve_read_config(db: Session, s3_config_id: int | None) -> S3Config | None:
    """Resolve an ``S3Config`` for reads (INV-3: checks ``is_readable``, never ``is_active``)."""
    if s3_config_id is None:
        return None
    config = db.get(S3Config, s3_config_id)
    if config is None or not getattr(config, "is_readable", True):
        return None
    return config


def effective_object(
    row: Any,
    variant: str = "original",
    *,
    exact_original: bool = False,
) -> EffectiveObjectDTO:
    """Single source of truth for selecting a row's cloud object key (enforces INV-2).

    Invariants enforced:
    - If ``row`` has ``edited_filename`` set (i.e. PII-masked / edited image) and
      ``exact_original`` is False:
      - ``variant == 'original'`` MUST use ``s3_object_key_edited``. If missing,
        returns ``must_use_local=True`` (never falls back to unedited ``s3_object_key``).
      - ``variant == 'thumbnail'`` MUST use ``s3_object_key_edited_thumbnail``. If
        missing, returns ``must_use_local=True`` (never falls back to unedited
        ``s3_object_key_thumbnail``).
    - Works identically across all 8 models (``DirectImageUpload``,
      ``EncounterSetImage``, ``EncounterFile``, ``EncounterFilePDF``,
      ``EncounterSetAttachment``, ``DiabeticRetinopathyReport``,
      ``GlaucomaReport``, ``AMDReport``).
    """
    s3_config_id = getattr(row, "s3_config_id", None)
    has_edited = bool(getattr(row, "edited_filename", None))

    if variant == "edited":
        key = getattr(row, "s3_object_key_edited", None)
        if has_edited and not key:
            return EffectiveObjectDTO(
                s3_config_id=s3_config_id,
                object_key=None,
                variant="edited",
                must_use_local=True,
                reason="edited_pending_sync",
            )
        return EffectiveObjectDTO(s3_config_id=s3_config_id, object_key=key, variant="edited")

    if variant == "edited_thumbnail":
        key = getattr(row, "s3_object_key_edited_thumbnail", None)
        if has_edited and not key:
            return EffectiveObjectDTO(
                s3_config_id=s3_config_id,
                object_key=None,
                variant="edited_thumbnail",
                must_use_local=True,
                reason="edited_thumbnail_pending_sync",
            )
        return EffectiveObjectDTO(s3_config_id=s3_config_id, object_key=key, variant="edited_thumbnail")

    if variant == "thumbnail":
        if has_edited and not exact_original:
            edited_thumb_key = getattr(row, "s3_object_key_edited_thumbnail", None)
            if not edited_thumb_key:
                return EffectiveObjectDTO(
                    s3_config_id=s3_config_id,
                    object_key=None,
                    variant="edited_thumbnail",
                    must_use_local=True,
                    reason="edited_thumbnail_pending_sync",
                )
            return EffectiveObjectDTO(
                s3_config_id=s3_config_id,
                object_key=edited_thumb_key,
                variant="edited_thumbnail",
            )
        return EffectiveObjectDTO(
            s3_config_id=s3_config_id,
            object_key=getattr(row, "s3_object_key_thumbnail", None),
            variant="thumbnail",
        )

    # variant == "original" (effective final image unless exact_original=True)
    if has_edited and not exact_original:
        edited_key = getattr(row, "s3_object_key_edited", None)
        if not edited_key:
            return EffectiveObjectDTO(
                s3_config_id=s3_config_id,
                object_key=None,
                variant="edited",
                must_use_local=True,
                reason="edited_pending_sync",
            )
        return EffectiveObjectDTO(
            s3_config_id=s3_config_id,
            object_key=edited_key,
            variant="edited",
        )

    return EffectiveObjectDTO(
        s3_config_id=s3_config_id,
        object_key=getattr(row, "s3_object_key", None),
        variant="original",
    )


def build_generation_key(relative_path: str, generation: int) -> str:
    """Build an immutable generation-scoped S3 object key from a relative POSIX path.

    Example: ``files/encounter_sets/2026-12-17/42/img.jpg`` with ``generation=3``
    -> ``files/encounter_sets/2026-12-17/42/img.g3.jpg``.
    """
    clean = validate_object_key(relative_path)
    if generation < 0:
        raise StorageConfigError("Generation must be >= 0.")
    if generation == 0:
        return clean
    p = Path(clean)
    new_name = f"{p.stem}.g{generation}{p.suffix}" if p.suffix else f"{p.name}.g{generation}"
    parent = p.parent.as_posix()
    key = new_name if parent in ("", ".") else f"{parent}/{new_name}"
    return validate_object_key(key)


def get_readable_storage_origins(db: Session) -> tuple[str, ...]:
    """Return validated ``https://host[:port]`` origins for all readable configs (short TTL cache)."""
    global _ORIGINS_CACHE
    now = time.monotonic()
    with _ORIGINS_CACHE_LOCK:
        if _ORIGINS_CACHE[0] > now:
            return _ORIGINS_CACHE[1]

    configs = db.execute(
        select(S3Config).where(S3Config.is_readable.is_(True))
    ).scalars().all()
    origins: list[str] = []
    seen: set[str] = set()
    for cfg in configs:
        origin = extract_storage_origin(cfg)
        if origin and origin not in seen:
            seen.add(origin)
            origins.append(origin)
    result = tuple(sorted(origins))
    with _ORIGINS_CACHE_LOCK:
        _ORIGINS_CACHE = (now + _ORIGINS_TTL_SECONDS, result)
    return result
