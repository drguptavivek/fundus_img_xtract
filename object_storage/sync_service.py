"""Transactional outbox, generation-fenced async sync worker, and facility backfill.

Design guarantees:
- **Local-first durability:** Never deletes local files; always keeps local + cloud mirror.
- **INV-1 (No PII EXIF in cloud):** Every image file runs through lossless
  ``strip_exif_data`` in the worker before upload.
- **INV-2 (No unedited PII leak):** Editing a row clears ``s3_object_key_edited*``
  and bumps ``s3_sync_generation`` inside the same transaction.
- **INV-5 (Fail-closed explicit binding):** If a project explicitly binds an
  inactive/archived store, ``enqueue_sync`` writes a visible ``failed`` outbox row
  instead of silently falling back to Global Default.
- **Compare-and-set pinning + generation fencing:** Concurrent workers for original
  and thumbnail pin to the exact same ``s3_config_id`` via ``WHERE s3_config_id IS NULL``,
  upload to immutable ``.g<gen>`` keys, publish conditionally on
  ``WHERE id = :id AND s3_sync_generation = :target_generation``, and immediately
  delete any uploaded key that lost a race or belongs to a deleted/excluded row.
"""
from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, event, select, update
from sqlalchemy.orm import Session

from auth.utils import utcnow
from encounter_sets.models import EncounterSetAttachment
from models import (
    AMDReport,
    BASE_DIR,
    DIRECT_UPLOAD_DIR,
    DR_PDF_DIR,
    GLAUCOMA_PDF_DIR,
    IMAGE_DIR,
    PDF_DIR,
    DiabeticRetinopathyReport,
    DirectImageUpload,
    EncounterFile,
    EncounterFilePDF,
    EncounterSetImage,
    GlaucomaReport,
    PatientEncounters,
    S3Config,
    S3SyncStatus,
    ZipFile,
)
from utils.fileUtils import abs_from_parts, get_thumbnail_path_direct
from utils.image_processing import get_thumbnail_filename, strip_exif_data
from utils.log_sanitize import sanitize_log_value

from .client import delete_object, put_bytes, upload_file_multipart
from .exceptions import StorageConfigError, StorageInactiveBindingError
from .resolver import build_generation_key, resolve_write_config

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("security.audit")

AMD_PDF_DIR = BASE_DIR / os.getenv("AMD_PDF_DIR", "files/amd_pdfs")
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"})
MAX_SYNC_ATTEMPTS = 5
MULTIPART_THRESHOLD_BYTES = 16 * 1024 * 1024

FILE_TYPE_TO_MODEL: dict[str, type] = {
    "encounter_set_image": EncounterSetImage,
    "encounter_set_attachment": EncounterSetAttachment,
    "direct_upload": DirectImageUpload,
    "encounter_file": EncounterFile,
    "encounter_file_pdf": EncounterFilePDF,
    "dr_report": DiabeticRetinopathyReport,
    "glaucoma_report": GlaucomaReport,
    "amd_report": AMDReport,
}
MODEL_TO_FILE_TYPE: dict[type, str] = {v: k for k, v in FILE_TYPE_TO_MODEL.items()}

VARIANT_TO_KEY_COLUMN: dict[str, str] = {
    "original": "s3_object_key",
    "edited": "s3_object_key_edited",
    "thumbnail": "s3_object_key_thumbnail",
    "edited_thumbnail": "s3_object_key_edited_thumbnail",
}

SUPPORTED_VARIANTS_BY_FILE_TYPE: dict[str, tuple[str, ...]] = {
    "encounter_set_image": ("original", "edited", "thumbnail", "edited_thumbnail"),
    "encounter_set_attachment": ("original",),
    "direct_upload": ("original", "edited", "thumbnail", "edited_thumbnail"),
    "encounter_file": ("original", "thumbnail"),
    "encounter_file_pdf": ("original",),
    "dr_report": ("original",),
    "glaucoma_report": ("original",),
    "amd_report": ("original",),
}


def file_type_for_row(row: Any) -> str:
    ft = MODEL_TO_FILE_TYPE.get(type(row))
    if not ft:
        raise ValueError(f"Unsupported object-storage model: {type(row).__name__}")
    return ft


def resolve_row_project_id(db: Session, row: Any) -> int | None:
    if hasattr(row, "project_id"):
        return getattr(row, "project_id", None)
    enc_id = getattr(row, "patient_encounter_id", None)
    if enc_id is not None:
        return db.execute(
            select(PatientEncounters.project_id).where(PatientEncounters.id == enc_id)
        ).scalar_one_or_none()
    return None


def _encounter_upload_date_str(db: Session, row: Any) -> str:
    enc_id = getattr(row, "patient_encounter_id", None)
    if enc_id is None:
        return ""
    upload_date = db.execute(
        select(ZipFile.upload_date)
        .join(PatientEncounters, PatientEncounters.zip_file_id == ZipFile.id)
        .where(PatientEncounters.id == enc_id)
    ).scalar_one_or_none()
    return upload_date.strftime("%Y_%m_%d") if upload_date else ""


def is_row_excluded(db: Session, file_type: str, row: Any) -> bool:
    """Return True if an EncounterSet row belongs to an actively excluded encounter."""
    if file_type not in ("encounter_set_image", "encounter_set_attachment"):
        return False
    enc_id = getattr(row, "patient_encounter_id", None)
    if enc_id is None:
        return False
    from encounter_sets.exclusion.models import EncounterExclusion

    return (
        db.execute(
            select(EncounterExclusion.id)
            .where(
                EncounterExclusion.original_encounter_id == enc_id,
                EncounterExclusion.status == "excluded",
            )
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )


def _find_in_dated_subdirs(base_dir: Path, filename: str) -> Path | None:
    """Return ``base_dir/<any dated subfolder>/filename`` if it exists (newest folder first)."""
    try:
        with os.scandir(base_dir) as it:
            subdirs = sorted((e.name for e in it if e.is_dir()), reverse=True)
    except OSError:
        return None
    for name in subdirs:
        candidate = base_dir / name / filename
        if candidate.is_file():
            return candidate
    return None


def _resolve_report_pdf(
    db: Session,
    row: Any,
    base_dir: Path,
    *,
    shared_dirs: tuple[Path, ...] = (),
) -> Path | None:
    """Locate a report PDF without relying on ``zip_file_id`` (project-mode encounters have none).

    Order: expected dated folder, folder root, any dated subfolder, then the same lookups in
    ``shared_dirs``. Returns the expected (non-existent) path when nothing is found so callers
    keep reporting it as missing.
    """
    name = getattr(row, "report_file_name", None)
    if not name:
        return None
    date_str = _encounter_upload_date_str(db, row)
    expected = (base_dir / date_str / name) if date_str else (base_dir / name)
    for directory in (base_dir, *shared_dirs):
        for candidate in (
            (directory / date_str / name) if date_str else None,
            directory / name,
        ):
            if candidate is not None and candidate.is_file():
                return candidate
        found = _find_in_dated_subdirs(directory, name)
        if found is not None:
            return found
    return expected


def resolve_local_path(db: Session, file_type: str, row: Any, variant: str = "original") -> Path | None:
    """Resolve the absolute local disk path for a ``(file_type, row, variant)``."""
    if variant not in SUPPORTED_VARIANTS_BY_FILE_TYPE.get(file_type, ()):
        return None

    if file_type == "encounter_set_image":
        folder_rel = getattr(row, "folder_rel", None)
        if not folder_rel:
            return None
        if variant == "original":
            return BASE_DIR / folder_rel / row.original_filename if row.original_filename else None
        if variant == "edited":
            return BASE_DIR / folder_rel / row.edited_filename if row.edited_filename else None
        if variant == "thumbnail":
            if not row.original_filename:
                return None
            thumb_name = get_thumbnail_filename(row.original_filename)
            candidate = BASE_DIR / folder_rel / "thumbnails" / thumb_name
            if candidate.exists():
                return candidate
            if row.thumbnail_filename and not row.edited_filename:
                return BASE_DIR / folder_rel / "thumbnails" / row.thumbnail_filename
            return candidate
        if variant == "edited_thumbnail":
            if not row.edited_filename:
                return None
            thumb_name = row.thumbnail_filename or get_thumbnail_filename(row.edited_filename)
            return BASE_DIR / folder_rel / "thumbnails" / thumb_name

    if file_type == "encounter_set_attachment":
        folder_rel = getattr(row, "folder_rel", None)
        fname = getattr(row, "stored_filename", None) or getattr(row, "original_filename", None)
        if not folder_rel or not fname:
            return None
        return BASE_DIR / folder_rel / fname

    if file_type == "direct_upload":
        folder_rel = getattr(row, "folder_rel", None)
        if not folder_rel:
            return None
        if variant == "original":
            return abs_from_parts(folder_rel, row.filename, "orig") if row.filename else None
        if variant == "edited":
            return abs_from_parts(folder_rel, row.edited_filename, "edited") if row.edited_filename else None
        if variant == "thumbnail":
            if not row.filename:
                return None
            return get_thumbnail_path_direct(folder_rel, row.filename, "orig")
        if variant == "edited_thumbnail":
            if not row.edited_filename:
                return None
            return get_thumbnail_path_direct(folder_rel, row.edited_filename, "edited")

    if file_type == "encounter_file":
        if not row.filename:
            return None
        date_str = _encounter_upload_date_str(db, row)
        base_dir = IMAGE_DIR / date_str if date_str else IMAGE_DIR
        if variant == "original":
            return base_dir / row.filename
        if variant == "thumbnail":
            thumb = row.thumbnail_filename or get_thumbnail_filename(row.filename)
            return base_dir / thumb

    if file_type == "encounter_file_pdf":
        if not row.filename:
            return None
        date_str = _encounter_upload_date_str(db, row)
        return (PDF_DIR / date_str / row.filename) if date_str else (PDF_DIR / row.filename)

    if file_type == "dr_report":
        return _resolve_report_pdf(db, row, DR_PDF_DIR)

    if file_type == "glaucoma_report":
        return _resolve_report_pdf(db, row, GLAUCOMA_PDF_DIR)

    if file_type == "amd_report":
        # AMD rows reuse the combined DR/glaucoma PDF: fall back to those folders so the
        # row resolves to the same local file (and therefore the same object key).
        return _resolve_report_pdf(db, row, AMD_PDF_DIR, shared_dirs=(DR_PDF_DIR, GLAUCOMA_PDF_DIR))

    return None


def _relative_posix_key(local_path: Path, file_type: str, row_id: int) -> str:
    try:
        return local_path.resolve().relative_to(BASE_DIR.resolve()).as_posix()
    except ValueError:
        return f"files/{file_type}/{row_id}/{local_path.name}"


# ---------------------------------------------------------------------------
# Post-commit Celery dispatch registration (safe under transactional rollback)
# ---------------------------------------------------------------------------

def _schedule_post_commit_dispatch(db: Session, operation: str, sync_id: int) -> None:
    pending: list[tuple[str, int]] = db.info.setdefault("_object_storage_dispatch_queue", [])
    pending.append((operation, sync_id))
    if db.info.get("_object_storage_dispatch_hooked"):
        return
    db.info["_object_storage_dispatch_hooked"] = True

    @event.listens_for(db, "after_commit", once=False)
    def _after_commit(session):
        items = session.info.pop("_object_storage_dispatch_queue", [])
        for op, sid in items:
            dispatch_sync_task(op, sid)

    @event.listens_for(db, "after_rollback", once=False)
    def _after_rollback(session):
        session.info.pop("_object_storage_dispatch_queue", None)


def dispatch_sync_task(operation: str, sync_id: int) -> bool:
    """Dispatch a Celery task on ``s3_sync`` queue; never raises on broker hiccups."""
    try:
        from celery_tasks.tasks.s3_tasks import delete_s3_object_task, sync_media_object_task

        if operation == "delete":
            delete_s3_object_task.delay(sync_id)
        else:
            sync_media_object_task.delay(sync_id)
        return True
    except Exception as exc:  # noqa: BLE001 - outbox Beat sweeper guarantees delivery
        logger.warning(
            "OBJECT_STORAGE_DISPATCH_DEFERRED op=%s sync_id=%s error=%s",
            sanitize_log_value(operation),
            sanitize_log_value(sync_id),
            sanitize_log_value(exc),
        )
        return False


# ---------------------------------------------------------------------------
# Transactional Outbox Producers (Single Entry Points)
# ---------------------------------------------------------------------------

def enqueue_delete(
    db: Session,
    *,
    s3_config_id: int | None,
    object_key: str | None,
    file_type: str,
    file_id: int,
    variant: str = "original",
    project_id: int | None = None,
    dispatch_after_commit: bool = True,
) -> S3SyncStatus | None:
    """Write a durable ``operation='delete'`` outbox record inside the current DB tx."""
    if not s3_config_id or not object_key:
        return None
    item = S3SyncStatus(
        s3_config_id=s3_config_id,
        project_id=project_id,
        file_type=file_type,
        file_id=file_id,
        variant=variant,
        operation="delete",
        object_key=object_key,
        target_generation=0,
        status="pending",
        attempt_count=0,
    )
    db.add(item)
    db.flush()
    if dispatch_after_commit:
        _schedule_post_commit_dispatch(db, "delete", item.id)
    return item


def enqueue_delete_for_row(
    db: Session,
    row: Any,
    *,
    variants: tuple[str, ...] | None = None,
    dispatch_after_commit: bool = True,
) -> list[S3SyncStatus]:
    """Enqueue durable cloud deletions for all synced keys on ``row`` before DB delete."""
    s3_config_id = getattr(row, "s3_config_id", None)
    if not s3_config_id:
        return []
    ft = file_type_for_row(row)
    proj_id = resolve_row_project_id(db, row)
    target_variants = variants or SUPPORTED_VARIANTS_BY_FILE_TYPE.get(ft, ("original",))
    created: list[S3SyncStatus] = []
    for var in target_variants:
        col = VARIANT_TO_KEY_COLUMN.get(var)
        if not col or not hasattr(row, col):
            continue
        key = getattr(row, col, None)
        if key:
            rec = enqueue_delete(
                db,
                s3_config_id=s3_config_id,
                object_key=key,
                file_type=ft,
                file_id=row.id,
                variant=var,
                project_id=proj_id,
                dispatch_after_commit=dispatch_after_commit,
            )
            if rec is not None:
                created.append(rec)
    return created


def cancel_pending_uploads_for_row(db: Session, file_type: str, file_id: int, *, reason: str = "excluded") -> int:
    """Remove pending/in-progress upload outbox rows for an excluded row without touching cloud objects."""
    _ = reason
    res = db.execute(
        delete(S3SyncStatus).where(
            S3SyncStatus.file_type == file_type,
            S3SyncStatus.file_id == file_id,
            S3SyncStatus.operation == "upload",
            S3SyncStatus.status.in_(("pending", "in_progress")),
        )
    )
    return int(res.rowcount or 0)


def bump_row_generation_and_clear_variants(
    db: Session,
    row: Any,
    *,
    clear_variants: tuple[str, ...] = (),
    enqueue_deletes_for_cleared: bool = True,
    dispatch_after_commit: bool = True,
) -> int:
    """Atomically bump ``s3_sync_generation``, clear specified cloud keys, and enqueue deletes."""
    model = type(row)
    ft = file_type_for_row(row)
    proj_id = resolve_row_project_id(db, row)
    old_config_id = getattr(row, "s3_config_id", None)

    values: dict[str, Any] = {model.s3_sync_generation: model.s3_sync_generation + 1}
    cleared_keys: list[tuple[str, str]] = []
    for var in clear_variants:
        col_name = VARIANT_TO_KEY_COLUMN.get(var)
        if col_name and hasattr(model, col_name):
            existing_key = getattr(row, col_name, None)
            if existing_key:
                cleared_keys.append((var, existing_key))
            values[getattr(model, col_name)] = None

    db.execute(update(model).where(model.id == row.id).values(values))
    db.refresh(row)

    if enqueue_deletes_for_cleared and old_config_id:
        for var, old_key in cleared_keys:
            enqueue_delete(
                db,
                s3_config_id=old_config_id,
                object_key=old_key,
                file_type=ft,
                file_id=row.id,
                variant=var,
                project_id=proj_id,
                dispatch_after_commit=dispatch_after_commit,
            )
    return int(getattr(row, "s3_sync_generation", 0) or 0)


def enqueue_sync(
    db: Session,
    row: Any,
    variant: str = "original",
    *,
    bump_generation: bool = False,
    clear_variants: tuple[str, ...] = (),
    dispatch_after_commit: bool = True,
) -> S3SyncStatus | None:
    """Pin storage config, bump generation if requested, and write an upload outbox row.

    Safe to call in every ingestion, edit, repull, rename, and restore workflow:
    - Returns ``None`` cleanly if no cloud storage is configured (local-only mode).
    - Writes a visible ``failed`` outbox row if the project is explicitly bound to an
      inactive/archived store (INV-5 fail-closed, never falls back to Global Default).
    """
    model = type(row)
    ft = file_type_for_row(row)
    if variant not in SUPPORTED_VARIANTS_BY_FILE_TYPE.get(ft, ()):
        raise ValueError(f"Variant {variant!r} not supported for {ft}")

    proj_id = resolve_row_project_id(db, row)
    if is_row_excluded(db, ft, row):
        return None

    if bump_generation or clear_variants:
        target_gen = bump_row_generation_and_clear_variants(
            db,
            row,
            clear_variants=clear_variants,
            enqueue_deletes_for_cleared=True,
            dispatch_after_commit=dispatch_after_commit,
        )
    else:
        target_gen = int(getattr(row, "s3_sync_generation", 0) or 0)

    try:
        cfg = resolve_write_config(
            db,
            project_id=proj_id,
            existing_s3_config_id=getattr(row, "s3_config_id", None),
        )
    except (StorageInactiveBindingError, StorageConfigError) as exc:
        logger.warning(
            "OBJECT_STORAGE_ENQUEUE_BLOCKED file_type=%s file_id=%s project_id=%s error=%s",
            sanitize_log_value(ft),
            sanitize_log_value(row.id),
            sanitize_log_value(proj_id),
            sanitize_log_value(exc),
        )
        existing_row = db.execute(
            select(S3SyncStatus).where(
                S3SyncStatus.file_type == ft,
                S3SyncStatus.file_id == row.id,
                S3SyncStatus.variant == variant,
                S3SyncStatus.operation == "upload",
            ).limit(1)
        ).scalar_one_or_none()
        if existing_row is not None:
            existing_row.s3_config_id = getattr(row, "s3_config_id", None)
            existing_row.project_id = proj_id
            existing_row.target_generation = target_gen
            existing_row.status = "failed"
            existing_row.attempt_count = (existing_row.attempt_count or 0) + 1
            existing_row.last_attempt_at = utcnow()
            existing_row.last_error = str(exc)[:1000]
            db.flush()
            return existing_row
        failed_item = S3SyncStatus(
            s3_config_id=getattr(row, "s3_config_id", None),
            project_id=proj_id,
            file_type=ft,
            file_id=row.id,
            variant=variant,
            operation="upload",
            target_generation=target_gen,
            status="failed",
            attempt_count=1,
            last_attempt_at=utcnow(),
            last_error=str(exc)[:1000],
        )
        db.add(failed_item)
        db.flush()
        return failed_item

    if cfg is None:
        return None

    # Compare-and-set pin s3_config_id if not yet pinned
    if getattr(row, "s3_config_id", None) is None:
        cas = db.execute(
            update(model)
            .where(model.id == row.id, model.s3_config_id.is_(None))
            .values(s3_config_id=cfg.id)
        )
        if cas.rowcount == 1:
            row.s3_config_id = cfg.id
        else:
            db.refresh(row)
            if row.s3_config_id is not None and row.s3_config_id != cfg.id:
                cfg = resolve_write_config(
                    db,
                    project_id=proj_id,
                    existing_s3_config_id=row.s3_config_id,
                )
                if cfg is None:
                    return None

    # Ensure target_gen >= 1 for first upload so generation keys are explicit (.g1, .g2, ...)
    if target_gen == 0:
        cas_gen = db.execute(
            update(model)
            .where(model.id == row.id, model.s3_sync_generation == 0)
            .values(s3_sync_generation=1)
        )
        if cas_gen.rowcount == 1:
            row.s3_sync_generation = 1
            target_gen = 1
        else:
            db.refresh(row)
            target_gen = int(getattr(row, "s3_sync_generation", 1) or 1)

    existing_upload = db.execute(
        select(S3SyncStatus).where(
            S3SyncStatus.file_type == ft,
            S3SyncStatus.file_id == row.id,
            S3SyncStatus.variant == variant,
            S3SyncStatus.operation == "upload",
        ).limit(1)
    ).scalar_one_or_none()

    if existing_upload is not None:
        existing_upload.s3_config_id = cfg.id
        existing_upload.project_id = proj_id
        existing_upload.target_generation = max(existing_upload.target_generation, target_gen)
        existing_upload.status = "pending"
        existing_upload.attempt_count = 0
        existing_upload.last_error = None
        existing_upload.synced_at = None
        db.flush()
        item = existing_upload
    else:
        item = S3SyncStatus(
            s3_config_id=cfg.id,
            project_id=proj_id,
            file_type=ft,
            file_id=row.id,
            variant=variant,
            operation="upload",
            target_generation=target_gen,
            status="pending",
            attempt_count=0,
        )
        db.add(item)
        db.flush()
    if dispatch_after_commit:
        _schedule_post_commit_dispatch(db, "upload", item.id)
    return item


def sync_repulled_encounter_set_image(
    encounter_set_image_id: int,
    clean_bytes: bytes,
    local_path: Path,
) -> None:
    """Propagate an in-place lossless image_repull overwrite to DB hash, thumb, cache, and cloud."""
    if not encounter_set_image_id:
        return
    from db_transaction_manager import transaction_scope
    from utils.image_processing import generate_thumbnail
    from utils.media_cache import bump_media_cache_version

    try:
        with transaction_scope() as db:
            img = db.get(EncounterSetImage, encounter_set_image_id)
            if img is None:
                return
            img.file_hash = hashlib.md5(clean_bytes).hexdigest()
            thumb_regenerated = False
            if not img.edited_filename and img.original_filename:
                thumb_name = get_thumbnail_filename(img.original_filename)
                thumb_path = local_path.parent / "thumbnails" / thumb_name
                thumb_path.parent.mkdir(parents=True, exist_ok=True)
                if generate_thumbnail(local_path, thumb_path):
                    img.thumbnail_filename = thumb_name
                    thumb_regenerated = True
            db.flush()
            enqueue_sync(db, img, "original", bump_generation=True)
            if thumb_regenerated:
                enqueue_sync(db, img, "thumbnail")
            bump_media_cache_version(str(img.uuid))
    except Exception as exc:  # noqa: BLE001 - local repull already succeeded
        logger.warning(
            "OBJECT_STORAGE_REPULL_SYNC_FAILED image_id=%s error=%s",
            encounter_set_image_id,
            sanitize_log_value(exc),
        )


# ---------------------------------------------------------------------------
# Worker Execution Functions
# ---------------------------------------------------------------------------

def execute_sync_upload(db: Session, sync_id: int, *, s3_client: Any = None) -> dict[str, Any]:
    """Execute one outbox upload job with INV-1 EXIF check + generation-fenced publish."""
    item = db.get(S3SyncStatus, sync_id)
    if item is None:
        return {"status": "missing", "sync_id": sync_id}
    if item.operation != "upload":
        return {"status": "wrong_operation", "sync_id": sync_id}
    if item.status == "success":
        return {"status": item.status, "sync_id": sync_id}

    model = FILE_TYPE_TO_MODEL.get(item.file_type)
    if model is None:
        item.status = "failed"
        item.last_error = f"Unknown file_type: {item.file_type}"
        db.flush()
        return {"status": "failed", "sync_id": sync_id, "error": item.last_error}

    row = db.get(model, item.file_id)
    if row is None:
        db.delete(item)
        db.flush()
        return {"status": "skipped", "sync_id": sync_id, "reason": "row_deleted"}

    if is_row_excluded(db, item.file_type, row):
        db.delete(item)
        db.flush()
        return {"status": "skipped", "sync_id": sync_id, "reason": "excluded"}

    current_gen = int(getattr(row, "s3_sync_generation", 0) or 0)
    if current_gen > item.target_generation:
        db.delete(item)
        db.flush()
        return {"status": "skipped", "sync_id": sync_id, "reason": "superseded_before_upload"}

    s3_config_id = item.s3_config_id or getattr(row, "s3_config_id", None)
    s3_config = db.get(S3Config, s3_config_id) if s3_config_id else None
    if s3_config is None or s3_config.is_archived:
        item.status = "failed"
        item.attempt_count += 1
        item.last_attempt_at = utcnow()
        item.last_error = f"Target S3Config id={s3_config_id} missing or archived."
        db.flush()
        return {"status": "failed", "sync_id": sync_id, "error": item.last_error}

    local_path = resolve_local_path(db, item.file_type, row, item.variant)
    if local_path is None or not local_path.is_file():
        item.status = "failed"
        item.attempt_count += 1
        item.last_attempt_at = utcnow()
        item.last_error = f"Local file not found for {item.file_type}:{item.file_id}:{item.variant}"
        db.flush()
        return {"status": "failed", "sync_id": sync_id, "error": item.last_error}

    item.status = "in_progress"
    item.attempt_count += 1
    item.last_attempt_at = utcnow()
    db.flush()

    key_col = VARIANT_TO_KEY_COLUMN[item.variant]
    old_key = getattr(row, key_col, None)
    rel_key = _relative_posix_key(local_path, item.file_type, item.file_id)
    new_key = build_generation_key(rel_key, item.target_generation)
    guessed_ct, _ = mimetypes.guess_type(local_path.name)
    content_type = guessed_ct or ("application/pdf" if local_path.suffix.lower() == ".pdf" else "application/octet-stream")

    try:
        file_size = local_path.stat().st_size
        is_image = local_path.suffix.lower() in IMAGE_EXTENSIONS
        if is_image:
            raw = local_path.read_bytes()
            # INV-1: lossless EXIF strip guaranteed before cloud upload
            payload = strip_exif_data(raw)
            upload_res = put_bytes(
                s3_config,
                object_key=new_key,
                data=payload,
                content_type=content_type,
                cache_control="private, max-age=300",
                metadata={
                    "file-type": item.file_type,
                    "file-id": str(item.file_id),
                    "variant": item.variant,
                    "generation": str(item.target_generation),
                },
                s3_client=s3_client,
            )
        elif file_size >= MULTIPART_THRESHOLD_BYTES:
            upload_res = upload_file_multipart(
                s3_config,
                local_path=local_path,
                object_key=new_key,
                content_type=content_type,
                cache_control="private, max-age=300",
                metadata={
                    "file-type": item.file_type,
                    "file-id": str(item.file_id),
                    "variant": item.variant,
                    "generation": str(item.target_generation),
                },
                s3_client=s3_client,
            )
        else:
            upload_res = put_bytes(
                s3_config,
                object_key=new_key,
                data=local_path.read_bytes(),
                content_type=content_type,
                cache_control="private, max-age=300",
                metadata={
                    "file-type": item.file_type,
                    "file-id": str(item.file_id),
                    "variant": item.variant,
                    "generation": str(item.target_generation),
                },
                s3_client=s3_client,
            )
    except Exception as exc:  # noqa: BLE001
        item.status = "failed"
        item.last_error = str(exc)[:1000]
        db.flush()
        logger.error(
            "OBJECT_STORAGE_SYNC_UPLOAD_FAILED sync_id=%s key=%s error=%s",
            sync_id,
            sanitize_log_value(new_key),
            sanitize_log_value(exc),
        )
        return {"status": "failed", "sync_id": sync_id, "error": item.last_error}

    # Conditional generation-fenced DB publish (also checks row still exists & not excluded)
    if is_row_excluded(db, item.file_type, row):
        _cleanup_unpublished_object(s3_config, new_key, s3_client=s3_client)
        db.delete(item)
        db.flush()
        return {"status": "skipped", "sync_id": sync_id, "reason": "excluded_mid_upload"}

    pub_res = db.execute(
        update(model)
        .where(
            model.id == item.file_id,
            model.s3_sync_generation == item.target_generation,
        )
        .values(**{key_col: new_key, "s3_config_id": s3_config.id})
    )
    if (pub_res.rowcount or 0) == 0:
        # Lost race (newer generation or hard-deleted mid-upload) -> clean up immediately!
        _cleanup_unpublished_object(s3_config, new_key, s3_client=s3_client)
        db.delete(item)
        db.flush()
        return {"status": "skipped", "sync_id": sync_id, "reason": "generation_race_lost"}

    item.status = "success"
    item.object_key = new_key
    item.content_sha256 = upload_res.sha256
    item.last_error = None
    item.synced_at = utcnow()
    db.flush()

    # Garbage-collect superseded generation key asynchronously
    if old_key and old_key != new_key:
        enqueue_delete(
            db,
            s3_config_id=s3_config.id,
            object_key=old_key,
            file_type=item.file_type,
            file_id=item.file_id,
            variant=item.variant,
            project_id=item.project_id,
        )

    return {
        "status": "success",
        "sync_id": sync_id,
        "object_key": new_key,
        "sha256": upload_res.sha256,
        "size_bytes": upload_res.size_bytes,
    }


def _cleanup_unpublished_object(s3_config: S3Config, object_key: str, *, s3_client: Any = None) -> None:
    try:
        delete_object(s3_config, object_key=object_key, s3_client=s3_client)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "OBJECT_STORAGE_ORPHAN_CLEANUP_FAILED config_id=%s key=%s error=%s",
            sanitize_log_value(s3_config.id),
            sanitize_log_value(object_key),
            sanitize_log_value(exc),
        )


def _report_key_shared_with_live_row(db: Session, object_key: str, s3_config_id: int) -> bool:
    """True if any report row still references ``object_key`` (AMD shares the DR/glaucoma object)."""
    for model in (DiabeticRetinopathyReport, GlaucomaReport, AMDReport):
        hit = db.execute(
            select(model.id)
            .where(model.s3_object_key == object_key, model.s3_config_id == s3_config_id)
            .limit(1)
        ).scalar_one_or_none()
        if hit is not None:
            return True
    return False


def execute_sync_delete(db: Session, sync_id: int, *, s3_client: Any = None) -> dict[str, Any]:
    """Execute one durable ``operation='delete'`` outbox record (single DeleteObject, GCS-safe)."""
    item = db.get(S3SyncStatus, sync_id)
    if item is None:
        return {"status": "missing", "sync_id": sync_id}
    if item.operation != "delete":
        return {"status": "wrong_operation", "sync_id": sync_id}
    if item.status == "success":
        return {"status": item.status, "sync_id": sync_id}
    if not item.object_key or not item.s3_config_id:
        db.delete(item)
        db.flush()
        return {"status": "skipped", "sync_id": sync_id}

    s3_config = db.get(S3Config, item.s3_config_id)
    if s3_config is None:
        db.delete(item)
        db.flush()
        return {"status": "skipped", "sync_id": sync_id}

    if _report_key_shared_with_live_row(db, item.object_key, item.s3_config_id):
        item.status = "success"
        item.last_error = "skipped: object key still referenced by another report row"
        item.synced_at = utcnow()
        db.flush()
        return {"status": "skipped", "sync_id": sync_id, "reason": "shared_key_in_use"}

    item.status = "in_progress"
    item.attempt_count += 1
    item.last_attempt_at = utcnow()
    db.flush()
    try:
        delete_object(s3_config, object_key=item.object_key, s3_client=s3_client)
        item.status = "success"
        item.last_error = None
        item.synced_at = utcnow()
        db.flush()
        return {"status": "success", "sync_id": sync_id, "deleted_key": item.object_key}
    except Exception as exc:  # noqa: BLE001
        item.status = "failed"
        item.last_error = str(exc)[:1000]
        db.flush()
        return {"status": "failed", "sync_id": sync_id, "error": item.last_error}


def sweep_outbox_items(db: Session, *, limit: int = 200, stale_pending_minutes: int = 2) -> list[tuple[str, int]]:
    """Find stale ``pending`` rows (lost dispatch) and retryable ``failed`` rows."""
    cutoff = utcnow() - timedelta(minutes=stale_pending_minutes)
    pending_stale = db.execute(
        select(S3SyncStatus)
        .where(S3SyncStatus.status == "pending", S3SyncStatus.updated_at <= cutoff)
        .order_by(S3SyncStatus.id.asc())
        .limit(limit)
    ).scalars().all()

    remaining = max(0, limit - len(pending_stale))
    retryable_failed: list[S3SyncStatus] = []
    if remaining > 0:
        retryable_failed = db.execute(
            select(S3SyncStatus)
            .where(
                S3SyncStatus.status == "failed",
                S3SyncStatus.attempt_count < MAX_SYNC_ATTEMPTS,
            )
            .order_by(S3SyncStatus.id.asc())
            .limit(remaining)
        ).scalars().all()
        for row in retryable_failed:
            row.status = "pending"
        db.flush()

    return [(r.operation, r.id) for r in (*pending_stale, *retryable_failed)]


# ---------------------------------------------------------------------------
# Facility Backfill Inspection & Batch Enqueueing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BackfillStatsDTO:
    file_type: str
    candidate_rows: int
    existing_files: int
    missing_files: int
    total_bytes: int
    enqueued_items: int


def scan_or_enqueue_backfill(
    db: Session,
    *,
    file_types: tuple[str, ...] | None = None,
    project_id: int | None = None,
    batch_size: int = 500,
    max_items: int | None = None,
    apply: bool = False,
    dispatch_after_commit: bool = True,
) -> list[BackfillStatsDTO]:
    """Inspect unsynced local objects across all 8 models, and optionally enqueue syncs."""
    selected = file_types or tuple(FILE_TYPE_TO_MODEL.keys())
    results: list[BackfillStatsDTO] = []
    total_enqueued = 0

    for ft in selected:
        model = FILE_TYPE_TO_MODEL[ft]
        variants = SUPPORTED_VARIANTS_BY_FILE_TYPE[ft]
        stmt = select(model).order_by(model.id.asc())
        if project_id is not None:
            if hasattr(model, "project_id"):
                stmt = stmt.where(model.project_id == project_id)
            elif hasattr(model, "patient_encounter_id"):
                stmt = stmt.join(
                    PatientEncounters, model.patient_encounter_id == PatientEncounters.id
                ).where(PatientEncounters.project_id == project_id)

        candidate_rows = 0
        existing_files = 0
        missing_files = 0
        total_bytes = 0
        enqueued_for_type = 0
        offset = 0

        while True:
            rows = db.execute(stmt.offset(offset).limit(batch_size)).scalars().all()
            if not rows:
                break
            offset += len(rows)

            for row in rows:
                if is_row_excluded(db, ft, row):
                    continue
                row_needed = False
                for var in variants:
                    key_col = VARIANT_TO_KEY_COLUMN[var]
                    if getattr(row, key_col, None):
                        continue
                    local_path = resolve_local_path(db, ft, row, var)
                    if local_path is None:
                        continue
                    if not local_path.is_file():
                        # Optional variants (edited/thumb) may simply not exist on disk
                        if var == "original":
                            missing_files += 1
                        continue
                    row_needed = True
                    existing_files += 1
                    try:
                        total_bytes += local_path.stat().st_size
                    except OSError:
                        pass

                    if apply:
                        if max_items is not None and total_enqueued >= max_items:
                            break
                        # Skip if already pending/in_progress
                        already = db.execute(
                            select(S3SyncStatus.id).where(
                                S3SyncStatus.file_type == ft,
                                S3SyncStatus.file_id == row.id,
                                S3SyncStatus.variant == var,
                                S3SyncStatus.operation == "upload",
                                S3SyncStatus.status.in_(("pending", "in_progress")),
                            ).limit(1)
                        ).scalar_one_or_none()
                        if already is None:
                            rec = enqueue_sync(
                                db,
                                row,
                                variant=var,
                                dispatch_after_commit=dispatch_after_commit,
                            )
                            if rec is not None and rec.status == "pending":
                                enqueued_for_type += 1
                                total_enqueued += 1
                if row_needed:
                    candidate_rows += 1
                if apply and max_items is not None and total_enqueued >= max_items:
                    break
            if apply and max_items is not None and total_enqueued >= max_items:
                break

        results.append(
            BackfillStatsDTO(
                file_type=ft,
                candidate_rows=candidate_rows,
                existing_files=existing_files,
                missing_files=missing_files,
                total_bytes=total_bytes,
                enqueued_items=enqueued_for_type,
            )
        )

    return results
