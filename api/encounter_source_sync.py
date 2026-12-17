"""Project-scoped JSON endpoints for bulk EncounterSet source updates."""

from flask import jsonify, request, url_for
from flask_login import current_user, login_required

from db_transaction_manager import transaction_scope
from encounter_sets import source_sync
from remidio_api_integration.errors import RemidioIntegrationError

from . import api_bp


@api_bp.post("/encounter-sets/projects/<int:project_id>/source-sync")
@login_required
def queue_encounter_source_sync(project_id: int):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(success=False, message="Send a JSON object."), 400
    try:
        with transaction_scope() as db:
            jobs = source_sync.create_jobs(db, project_id=project_id, user=current_user, payload=payload)
    except (source_sync.SourceSyncError, RemidioIntegrationError) as exc:
        return jsonify(success=False, message=str(exc)), 400
    source_sync.dispatch(jobs, user_id=current_user.id)
    progress_url = url_for(
        "fundus_api.encounter_source_sync_progress", project_id=project_id, job_id=list(jobs.values()),
    )
    return jsonify(success=True, data={"progress_url": progress_url, "job_ids": jobs}), 202


@api_bp.get("/encounter-sets/projects/<int:project_id>/source-sync/progress")
@login_required
def encounter_source_sync_progress(project_id: int):
    ids = request.args.getlist("job_id", type=int)
    if not 1 <= len(ids) <= 2:
        return jsonify(success=False, message="Supply one or two source sync job IDs."), 400
    try:
        with transaction_scope() as db:
            jobs = source_sync.job_progress(db, project_id=project_id, user=current_user, job_ids=ids)
    except source_sync.SourceSyncError as exc:
        return jsonify(success=False, message=str(exc)), 403
    if len(jobs) != len(set(ids)):
        return jsonify(success=False, message="Source sync job not found."), 404
    return jsonify(success=True, data={"jobs": jobs})
