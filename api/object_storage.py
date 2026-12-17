"""RESTful JSON API for Global & Project-Scoped Cloud Object Storage."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any

from flask import jsonify, request
from flask_login import current_user, login_required

from auth.roles import roles_required
from authz.project_access import can_manage_project_storage
from db_transaction_manager import get_db_session, transaction_scope
from object_storage.client import probe_connection
from object_storage.exceptions import (
    ObjectStorageError,
    StorageClientError,
    StorageConfigError,
    StorageEncryptionError,
    StorageNotFoundError,
    StorageValidationError,
)
from object_storage.key_rotation import get_encryption_key_status, rotate_signing_pepper
from object_storage.service import (
    archive_storage_config,
    count_objects_breakdown_for_config,
    create_storage_config,
    get_storage_config,
    get_sync_stats,
    list_storage_configs,
    list_sync_items,
    project_storage_panel_context,
    reset_failed_syncs_for_retry,
    reset_sync_item_for_retry,
    set_default_global_config,
    set_project_storage_binding,
    test_saved_config_connection,
    toggle_config_active,
    update_storage_config,
)

from . import api_bp


def _serialize(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, "__dataclass_fields__"):
        return _serialize(asdict(obj))
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_serialize(v) for v in obj]
    return obj


def _payload() -> dict[str, Any]:
    if request.is_json:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise StorageValidationError("JSON body must be an object.")
        return data
    return {k: v for k, v in request.form.items()}


def _bool_value(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _optional_int(value: Any, *, field_name: str) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, bool):
        raise StorageValidationError(f"{field_name} must be an integer.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise StorageValidationError(f"{field_name} must be an integer.") from exc
    if parsed <= 0:
        raise StorageValidationError(f"{field_name} must be a positive integer.")
    return parsed


def _error_response(exc: Exception):
    if isinstance(exc, StorageValidationError):
        return jsonify({"success": False, "error": "validation_error", "message": str(exc)}), 400
    if isinstance(exc, StorageNotFoundError):
        return jsonify({"success": False, "error": "not_found", "message": str(exc)}), 404
    if isinstance(exc, StorageConfigError):
        return jsonify({"success": False, "error": "config_conflict", "message": str(exc)}), 409
    if isinstance(exc, (StorageClientError, StorageEncryptionError)):
        return jsonify({"success": False, "error": "storage_error", "message": str(exc)}), 502
    if isinstance(exc, ObjectStorageError):
        return jsonify({"success": False, "error": "object_storage_error", "message": str(exc)}), 400
    raise exc


def _is_system_admin() -> bool:
    return bool(current_user and current_user.is_authenticated and current_user.has_role("admin"))


def _forbidden(message: str = "Forbidden: insufficient permissions for cloud object storage."):
    return jsonify({"success": False, "error": "forbidden", "message": message}), 403


def _can_manage_config(db, config_id: int) -> bool:
    if _is_system_admin():
        return True
    try:
        cfg = get_storage_config(db, config_id)
    except StorageNotFoundError:
        return False
    return (
        cfg.scope == "project"
        and cfg.project_id is not None
        and can_manage_project_storage(db, current_user, project_id=cfg.project_id)
    )


@api_bp.route("/object-storage/configs", methods=["GET"])
@login_required
def api_list_storage_configs():
    try:
        scope = (request.args.get("scope") or "").strip() or None
        project_id = _optional_int(request.args.get("project_id"), field_name="project_id")
        include_archived = _bool_value(request.args.get("include_archived"), default=False)
        with get_db_session() as db:
            if _is_system_admin():
                items = list_storage_configs(
                    db,
                    scope=scope,
                    project_id=project_id,
                    include_archived=include_archived,
                )
            else:
                if project_id is None or not can_manage_project_storage(db, current_user, project_id=project_id):
                    return _forbidden("System admin or project-wide project_admin access for the requested project is required.")
                if scope == "global":
                    items = [
                        cfg
                        for cfg in list_storage_configs(db, scope="global", include_archived=False)
                        if cfg.is_active
                    ]
                elif scope == "project":
                    items = list_storage_configs(
                        db,
                        scope="project",
                        project_id=project_id,
                        include_archived=include_archived,
                    )
                else:
                    globals_active = [
                        cfg
                        for cfg in list_storage_configs(db, scope="global", include_archived=False)
                        if cfg.is_active
                    ]
                    proj_cfgs = list_storage_configs(
                        db,
                        scope="project",
                        project_id=project_id,
                        include_archived=include_archived,
                    )
                    items = globals_active + proj_cfgs
        return jsonify({"success": True, "configs": _serialize(items)})
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/configs", methods=["POST"])
@login_required
def api_create_storage_config():
    try:
        data = _payload()
        scope = str(data.get("scope") or "global").strip().lower()
        project_id = _optional_int(data.get("project_id"), field_name="project_id")
        set_default_global = _bool_value(data.get("set_default_global"), default=False)
        with transaction_scope() as db:
            if not _is_system_admin():
                if (
                    scope != "project"
                    or project_id is None
                    or set_default_global
                    or not can_manage_project_storage(db, current_user, project_id=project_id)
                ):
                    return _forbidden("Project admins may only create project-specific storage configs for their own project.")
            dto = create_storage_config(
                db,
                actor_user_id=current_user.id,
                scope=scope,
                project_id=project_id,
                name=str(data.get("name") or ""),
                provider=str(data.get("provider") or "other"),
                bucket_name=str(data.get("bucket_name") or ""),
                region=str(data.get("region") or ""),
                access_key=str(data.get("access_key") or ""),
                secret_key=str(data.get("secret_key") or ""),
                endpoint_url=data.get("endpoint_url"),
                provider_account_id=data.get("provider_account_id"),
                key_prefix=str(data.get("key_prefix") or "eyeimgmgr"),
                addressing_style=str(data.get("addressing_style") or "auto"),
                is_active=_bool_value(data.get("is_active"), default=True),
                set_default_global=set_default_global,
            )
            # Optionally bind project immediately when creating a project-specific store
            if scope == "project" and project_id is not None and _bool_value(data.get("bind_to_project"), default=False):
                set_project_storage_binding(
                    db,
                    project_id=project_id,
                    s3_config_id=dto.id,
                    actor_user_id=current_user.id,
                    reason="Created and bound project-specific cloud storage",
                )
        return jsonify({"success": True, "config": _serialize(dto), "message": f"Created storage configuration '{dto.name}'."}), 201
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/configs/<int:config_id>", methods=["GET"])
@login_required
def api_get_storage_config(config_id: int):
    try:
        with get_db_session() as db:
            if not _can_manage_config(db, config_id):
                return _forbidden()
            dto = get_storage_config(db, config_id)
            breakdown = count_objects_breakdown_for_config(db, config_id)
        return jsonify({"success": True, "config": _serialize(dto), "object_breakdown": breakdown})
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/configs/<int:config_id>", methods=["PUT", "POST"])
@login_required
def api_update_storage_config(config_id: int):
    try:
        data = _payload()
        kwargs: dict[str, Any] = {"actor_user_id": current_user.id}
        for field in (
            "name",
            "provider",
            "bucket_name",
            "region",
            "endpoint_url",
            "provider_account_id",
            "key_prefix",
            "addressing_style",
            "access_key",
            "secret_key",
        ):
            if field in data:
                kwargs[field] = data[field]
        for bfield in ("is_active", "is_readable", "allow_pinned_overwrites"):
            if bfield in data:
                kwargs[bfield] = _bool_value(data[bfield])
        with transaction_scope() as db:
            if not _can_manage_config(db, config_id):
                return _forbidden()
            dto = update_storage_config(db, config_id, **kwargs)
        return jsonify({"success": True, "config": _serialize(dto), "message": f"Updated storage configuration '{dto.name}'."})
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/configs/<int:config_id>/test", methods=["POST"])
@login_required
def api_test_saved_storage_config(config_id: int):
    try:
        with get_db_session() as db:
            if not _can_manage_config(db, config_id):
                return _forbidden()
            result = test_saved_config_connection(db, config_id, resolve_dns=True)
        status = 200 if result.ok else 400
        return jsonify({"success": result.ok, "probe": _serialize(result), "message": "Connection verified." if result.ok else (result.error or "Connection probe failed.")}), status
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/configs/test-draft", methods=["POST"])
@login_required
def api_test_draft_storage_config():
    try:
        data = _payload()
        if not _is_system_admin():
            project_id = _optional_int(data.get("project_id"), field_name="project_id")
            with get_db_session() as db:
                if project_id is None or not can_manage_project_storage(db, current_user, project_id=project_id):
                    return _forbidden("Project admins must specify an authorized project_id to test draft storage settings.")
        result = probe_connection(
            provider=str(data.get("provider") or "other"),
            bucket_name=str(data.get("bucket_name") or ""),
            region=str(data.get("region") or ""),
            access_key=str(data.get("access_key") or ""),
            secret_key=str(data.get("secret_key") or ""),
            endpoint_url=data.get("endpoint_url"),
            provider_account_id=data.get("provider_account_id"),
            addressing_style=str(data.get("addressing_style") or "auto"),
            key_prefix=str(data.get("key_prefix") or "eyeimgmgr"),
            resolve_dns=True,
        )
        status = 200 if result.ok else 400
        return jsonify({"success": result.ok, "probe": _serialize(result), "message": "Connection verified." if result.ok else (result.error or "Connection probe failed.")}), status
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/configs/<int:config_id>/set-default-global", methods=["POST"])
@roles_required("admin")
def api_set_default_global_storage_config(config_id: int):
    try:
        with transaction_scope() as db:
            dto = set_default_global_config(db, config_id, actor_user_id=current_user.id)
        return jsonify({"success": True, "config": _serialize(dto), "message": f"'{dto.name}' is now the default global storage."})
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/configs/<int:config_id>/toggle-active", methods=["POST"])
@login_required
def api_toggle_storage_config_active(config_id: int):
    try:
        data = _payload() if (request.is_json or request.form) else {}
        with transaction_scope() as db:
            if not _can_manage_config(db, config_id):
                return _forbidden()
            current = get_storage_config(db, config_id)
            target_active = _bool_value(data["is_active"]) if "is_active" in data else (not current.is_active)
            dto = toggle_config_active(db, config_id, is_active=target_active, actor_user_id=current_user.id)
        state = "activated" if dto.is_active else "deactivated for new writes (existing objects remain readable)"
        return jsonify({"success": True, "config": _serialize(dto), "message": f"Configuration '{dto.name}' {state}."})
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/configs/<int:config_id>/archive", methods=["POST"])
@login_required
def api_archive_storage_config(config_id: int):
    try:
        with transaction_scope() as db:
            if not _can_manage_config(db, config_id):
                return _forbidden()
            dto = archive_storage_config(db, config_id, actor_user_id=current_user.id)
        return jsonify({"success": True, "config": _serialize(dto), "message": f"Archived storage configuration '{dto.name}'."})
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/configs/<int:config_id>/rotate-pepper", methods=["POST"])
@login_required
def api_rotate_storage_config_pepper(config_id: int):
    try:
        with transaction_scope() as db:
            if not _can_manage_config(db, config_id):
                return _forbidden()
            result = rotate_signing_pepper(db, config_id, actor_user_id=current_user.id, auto=False)
        return jsonify({
            "success": True,
            "rotation": _serialize(result),
            "message": f"URL signing pepper rotated (previous pepper remains valid for {result.grace_period_hours}h).",
        })
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/encryption/status", methods=["GET"])
@roles_required("admin")
def api_object_storage_encryption_status():
    try:
        with get_db_session() as db:
            status = get_encryption_key_status(db)
        return jsonify({"success": True, "encryption": _serialize(status)})
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/projects/<int:project_id>/storage-config", methods=["GET"])
@login_required
def api_get_project_storage_config(project_id: int):
    try:
        with get_db_session() as db:
            if not can_manage_project_storage(db, current_user, project_id=project_id):
                return _forbidden()
            ctx = project_storage_panel_context(db, project_id)
        return jsonify({"success": True, **_serialize(ctx)})
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/projects/<int:project_id>/storage-config", methods=["PUT", "POST"])
@login_required
def api_put_project_storage_config(project_id: int):
    try:
        data = _payload()
        raw_cfg = data.get("s3_config_id")
        if raw_cfg in (None, "", "default", "default_global"):
            s3_config_id = None
        else:
            s3_config_id = _optional_int(raw_cfg, field_name="s3_config_id")
        reason = data.get("reason")
        with transaction_scope() as db:
            if not can_manage_project_storage(db, current_user, project_id=project_id):
                return _forbidden()
            binding = set_project_storage_binding(
                db,
                project_id=project_id,
                s3_config_id=s3_config_id,
                actor_user_id=current_user.id,
                reason=str(reason) if reason is not None else None,
            )
            ctx = project_storage_panel_context(db, project_id)
        return jsonify({
            "success": True,
            "binding": _serialize(binding),
            **_serialize(ctx),
            "message": "Project cloud storage configuration updated (applies to new objects going forward).",
        })
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/sync/stats", methods=["GET"])
@roles_required("admin")
def api_object_storage_sync_stats():
    try:
        s3_config_id = _optional_int(request.args.get("s3_config_id"), field_name="s3_config_id")
        project_id = _optional_int(request.args.get("project_id"), field_name="project_id")
        with get_db_session() as db:
            stats = get_sync_stats(db, s3_config_id=s3_config_id, project_id=project_id)
        return jsonify({"success": True, **stats})
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/sync/items", methods=["GET"])
@roles_required("admin")
def api_object_storage_sync_items():
    try:
        s3_config_id = _optional_int(request.args.get("s3_config_id"), field_name="s3_config_id")
        project_id = _optional_int(request.args.get("project_id"), field_name="project_id")
        status = (request.args.get("status") or "").strip() or None
        operation = (request.args.get("operation") or "").strip() or None
        limit = _optional_int(request.args.get("limit"), field_name="limit") or 100
        offset = int(request.args.get("offset") or 0)
        if offset < 0:
            raise StorageValidationError("offset must be >= 0.")
        with get_db_session() as db:
            payload = list_sync_items(
                db,
                s3_config_id=s3_config_id,
                project_id=project_id,
                status=status,
                operation=operation,
                limit=limit,
                offset=offset,
            )
        return jsonify({"success": True, **payload})
    except ValueError:
        return _error_response(StorageValidationError("offset must be an integer."))
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/sync/<int:sync_id>/retry", methods=["POST"])
@roles_required("admin")
def api_retry_object_storage_sync_item(sync_id: int):
    try:
        from object_storage.sync_service import dispatch_sync_task

        with transaction_scope() as db:
            item = reset_sync_item_for_retry(db, sync_id)
            item_id = item.id
            operation = item.operation
            status = item.status
        dispatched = dispatch_sync_task(operation, item_id)
        return jsonify({
            "success": True,
            "sync_id": item_id,
            "status": status,
            "dispatched": dispatched,
            "message": "Sync item queued for retry.",
        })
    except ObjectStorageError as exc:
        return _error_response(exc)


@api_bp.route("/object-storage/sync/retry-all-failed", methods=["POST"])
@roles_required("admin")
def api_retry_all_failed_object_storage_syncs():
    try:
        from models import S3SyncStatus
        from object_storage.sync_service import dispatch_sync_task

        data = _payload() if (request.is_json or request.form) else {}
        s3_config_id = _optional_int(data.get("s3_config_id"), field_name="s3_config_id")
        project_id = _optional_int(data.get("project_id"), field_name="project_id")
        with transaction_scope() as db:
            ids = reset_failed_syncs_for_retry(db, s3_config_id=s3_config_id, project_id=project_id)
            ops = {
                row.id: row.operation
                for row in db.query(S3SyncStatus).filter(S3SyncStatus.id.in_(ids)).all()
            } if ids else {}
        dispatched = sum(1 for sid in ids if dispatch_sync_task(ops.get(sid, "upload"), sid))
        return jsonify({
            "success": True,
            "requeued_count": len(ids),
            "dispatched_count": dispatched,
            "message": f"Re-queued {len(ids)} failed sync item(s).",
        })
    except ObjectStorageError as exc:
        return _error_response(exc)
