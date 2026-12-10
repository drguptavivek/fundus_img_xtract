"""Pages for excluding EncounterSets; mutations go through the exclusion API."""
from __future__ import annotations

from flask import abort, render_template, request
from flask_login import current_user, login_required

from db_transaction_manager import get_db_session
from encounter_sets.exclusion import (
    EncounterExclusionError,
    ExclusionNotFound,
    list_exclusions,
    list_requests,
    preview_exclusion,
)

from . import bp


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
