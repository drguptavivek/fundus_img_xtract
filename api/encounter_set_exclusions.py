"""JSON (and HTMX) API for excluding whole EncounterSets from the live system.

See docs/API/encounter-set-exclusions/README.md.
"""
from __future__ import annotations

from flask import abort, current_app, jsonify, request, send_file, url_for
from flask_login import current_user, login_required

from db_transaction_manager import get_db_session, transaction_scope
from encounter_sets.exclusion import (
    approve_request,
    build_excluded_viewer,
    clear_notification_caches,
    decline_request,
    list_requests,
    EncounterExclusionError,
    exclude_encounter,
    get_exclusion,
    list_exclusions,
    preview_exclusion,
    resolve_excluded_image,
    restore_exclusion,
)
from utils.log_sanitize import sanitize_log_value

from . import api_bp
from .encounter_viewer import viewer_response


def _error(exc: EncounterExclusionError):
    return jsonify({"success": False, "error": exc.code, "message": str(exc)}), exc.status_code


def _payload() -> dict:
    return request.get_json(silent=True) or request.form.to_dict()


def _htmx_redirect(body: dict, status: int, location: str):
    response = jsonify(body)
    response.status_code = status
    if request.headers.get("HX-Request") == "true":
        response.headers["HX-Redirect"] = location
    return response


@api_bp.route("/encounter-sets/<string:encounter_uuid>/exclusion-preview", methods=["GET"])
@login_required
def encounter_set_exclusion_preview(encounter_uuid: str):
    try:
        with get_db_session() as db:
            dto = preview_exclusion(db, user=current_user, encounter_uuid=encounter_uuid)
    except EncounterExclusionError as exc:
        return _error(exc)
    return jsonify({"success": True, "preview": dto.to_dict()})


@api_bp.route("/encounter-sets/<string:encounter_uuid>/exclusion", methods=["POST"])
@login_required
def encounter_set_exclude(encounter_uuid: str):
    reason = _payload().get("reason")
    try:
        with transaction_scope() as db:
            dto = exclude_encounter(db, user=current_user, encounter_uuid=encounter_uuid, reason=reason)
    except EncounterExclusionError as exc:
        return _error(exc)
    current_app.logger.info(
        "EncounterSet excluded encounter_id=%s exclusion=%s by user_id=%s",
        dto.original_encounter_id,
        sanitize_log_value(dto.uuid),
        current_user.id,
    )
    location = url_for("verify_encounter_set.encounter_exclusions_page", highlight=dto.uuid)
    return _htmx_redirect({"success": True, "exclusion": dto.to_dict(), "redirect_url": location}, 201, location)


@api_bp.route("/encounter-set-exclusions", methods=["GET"])
@login_required
def encounter_set_exclusions_list():
    status = (request.args.get("status") or "").strip() or None
    try:
        limit = int(request.args.get("limit") or 200)
    except ValueError:
        return jsonify({"success": False, "error": "validation_error", "message": "limit must be an integer."}), 400
    try:
        with get_db_session() as db:
            rows = list_exclusions(db, user=current_user, status=status, limit=limit)
    except EncounterExclusionError as exc:
        return _error(exc)
    return jsonify({"success": True, "exclusions": [row.to_dict() for row in rows]})


@api_bp.route("/encounter-set-exclusions/<string:exclusion_uuid>", methods=["GET"])
@login_required
def encounter_set_exclusion_detail(exclusion_uuid: str):
    try:
        with get_db_session() as db:
            dto = get_exclusion(db, user=current_user, exclusion_uuid=exclusion_uuid)
    except EncounterExclusionError as exc:
        return _error(exc)
    return jsonify({"success": True, "exclusion": dto.to_dict()})


@api_bp.route("/encounter-set-exclusions/<string:exclusion_uuid>/restore", methods=["POST"])
@login_required
def encounter_set_exclusion_restore(exclusion_uuid: str):
    try:
        with transaction_scope() as db:
            dto = restore_exclusion(db, user=current_user, exclusion_uuid=exclusion_uuid)
    except EncounterExclusionError as exc:
        return _error(exc)
    current_app.logger.info(
        "EncounterSet restored encounter_id=%s exclusion=%s by user_id=%s",
        dto.original_encounter_id,
        sanitize_log_value(dto.uuid),
        current_user.id,
    )
    location = url_for("verify_encounter_set.encounter_exclusions_page", highlight=dto.uuid)
    return _htmx_redirect({"success": True, "exclusion": dto.to_dict(), "redirect_url": location}, 200, location)


# --- grader-raised exclusion requests (reviewer side) --------------------------

def _note() -> str | None:
    return _payload().get("note") or request.headers.get("HX-Prompt")


@api_bp.route("/encounter-set-exclusion-requests", methods=["GET"])
@login_required
def encounter_set_exclusion_requests_list():
    status = (request.args.get("status") if "status" in request.args else "pending") or None
    try:
        with get_db_session() as db:
            rows = list_requests(db, user=current_user, status=status)
    except EncounterExclusionError as exc:
        return _error(exc)
    return jsonify({"success": True, "requests": [row.to_dict() for row in rows]})


@api_bp.route("/encounter-set-exclusion-requests/<string:request_uuid>/approve", methods=["POST"])
@login_required
def encounter_set_exclusion_request_approve(request_uuid: str):
    try:
        with transaction_scope() as db:
            dto, notified = approve_request(db, user=current_user, request_uuid=request_uuid, note=_note())
    except EncounterExclusionError as exc:
        return _error(exc)
    clear_notification_caches(notified)
    location = url_for("verify_encounter_set.encounter_exclusions_page", highlight=dto.exclusion_uuid)
    return _htmx_redirect({"success": True, "request": dto.to_dict(), "redirect_url": location}, 200, location)


@api_bp.route("/encounter-set-exclusion-requests/<string:request_uuid>/decline", methods=["POST"])
@login_required
def encounter_set_exclusion_request_decline(request_uuid: str):
    try:
        with transaction_scope() as db:
            dto, notified = decline_request(db, user=current_user, request_uuid=request_uuid, note=_note())
    except EncounterExclusionError as exc:
        return _error(exc)
    clear_notification_caches(notified)
    location = url_for("verify_encounter_set.encounter_exclusions_page")
    return _htmx_redirect({"success": True, "request": dto.to_dict(), "redirect_url": location}, 200, location)


# --- read-only viewer for an excluded set --------------------------------------

@api_bp.route("/encounter-set-exclusions/<string:exclusion_uuid>/viewer", methods=["GET"])
@login_required
def encounter_set_exclusion_viewer(exclusion_uuid: str):
    """Evidence viewer for an excluded EncounterSet (JSON, or the shared HTMX partial)."""
    try:
        with get_db_session() as db:
            dto = build_excluded_viewer(db, user=current_user, exclusion_uuid=exclusion_uuid)
    except EncounterExclusionError as exc:
        return _error(exc)
    return viewer_response(dto)


@api_bp.route("/encounter-set-exclusions/<string:exclusion_uuid>/images/<string:image_uuid>", methods=["GET"])
@login_required
def encounter_set_exclusion_image(exclusion_uuid: str, image_uuid: str):
    """Serve one quarantined non-PII image (variant=final|thumbnail) to an authorized reviewer."""
    try:
        with get_db_session() as db:
            found = resolve_excluded_image(
                db,
                user=current_user,
                exclusion_uuid=exclusion_uuid,
                image_uuid=image_uuid,
                variant=(request.args.get("variant") or "final").strip().lower(),
            )
    except EncounterExclusionError:
        abort(404)
    try:
        response = send_file(found.path, mimetype=found.media_type, as_attachment=False, download_name=found.filename)
    except (FileNotFoundError, NotADirectoryError):
        # Restoration can move the file between authorization and opening it.
        abort(404)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
