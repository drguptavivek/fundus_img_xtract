"""Pages for excluding EncounterSets; mutations go through the exclusion API."""
from __future__ import annotations

from flask import abort, render_template, request, url_for
from flask_login import current_user, login_required

from data_authorization.service import user_has_any_project_role
from db_transaction_manager import get_db_session
from encounter_sets.exclusion import (
    EncounterExclusionError,
    ExclusionNotFound,
    get_exclusion,
    list_exclusions,
    list_requests,
    preview_exclusion,
)
from encounter_sets.exclusion.service import EXCLUDE_PROJECT_ROLES, can_review_exclusion_encounter

from . import bp


@bp.app_context_processor
def exclusion_navigation():
    def can_review_project_exclusions():
        if not current_user.is_authenticated:
            return False
        with get_db_session() as db:
            return user_has_any_project_role(db, user_id=current_user.id, role_names=EXCLUDE_PROJECT_ROLES)

    return {"can_review_project_exclusions": can_review_project_exclusions}


@bp.route("/exclusions", methods=["GET"])
@login_required
def encounter_exclusions_page():
    status = (request.args.get("status") or "").strip() or None
    try:
        with get_db_session() as db:
            exclusions = list_exclusions(db, user=current_user, status=status)
            pending_requests = list_requests(db, user=current_user, status="pending")
    except EncounterExclusionError:
        abort(400)
    return render_template(
        "verify_encounter_set/exclusions.html",
        exclusions=exclusions,
        pending_requests=pending_requests,
        status=status,
        highlight=request.args.get("highlight"),
    )


@bp.route("/exclusions/new/<string:encounter_uuid>", methods=["GET"])
@login_required
def encounter_exclusion_confirm_page(encounter_uuid: str):
    try:
        with get_db_session() as db:
            preview = preview_exclusion(db, user=current_user, encounter_uuid=encounter_uuid)
    except ExclusionNotFound:
        abort(404)
    except EncounterExclusionError:
        abort(400)
    return render_template("verify_encounter_set/exclusion_confirm.html", preview=preview)


@bp.route("/exclusions/view/<string:exclusion_uuid>", methods=["GET"])
@login_required
def excluded_encounter_view_page(exclusion_uuid: str):
    """Read-only viewer shell for an excluded set; data comes from the exclusion API."""
    try:
        with get_db_session() as db:
            get_exclusion(db, user=current_user, exclusion_uuid=exclusion_uuid)
    except ExclusionNotFound:
        abort(404)
    return render_template(
        "encounter_viewer/page.html",
        viewer_endpoint=url_for("fundus_api.encounter_set_exclusion_viewer", exclusion_uuid=exclusion_uuid),
        back_url=url_for("verify_encounter_set.encounter_exclusions_page"),
        back_label="Excluded encounter sets",
    )


@bp.route("/exclusions/encounter/<int:encounter_id>/view", methods=["GET"])
@login_required
def encounter_view_page(encounter_id: int):
    """Viewer shell for a live set (pending requests, restored sets); the API enforces access."""
    with get_db_session() as db:
        if not can_review_exclusion_encounter(db, user=current_user, encounter_id=encounter_id):
            abort(404)
    return render_template(
        "encounter_viewer/page.html",
        viewer_endpoint=url_for("fundus_api.encounter_viewer_encounter", encounter_id=encounter_id),
        back_url=url_for("verify_encounter_set.encounter_exclusions_page"),
        back_label="Excluded encounter sets",
    )
