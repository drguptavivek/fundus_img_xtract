"""Durable verification job API; see docs/API/encounter-set-verification/."""
from flask import jsonify, request, url_for
from flask_login import current_user, login_required
from encounter_sets.verification import jobs
from encounter_sets.verification.service import VerificationError
from . import api_bp


def _response(job):
    if job is None:
        return None
    return {**job.to_dict(), "status_url": url_for("fundus_api.get_encounter_set_verification_job", token=job.token)}


@api_bp.route("/projects/<int:project_id>/encounter-set-verification-jobs", methods=["POST"])
@login_required
def create_encounter_set_verification_job(project_id):
    try:
        selection = jobs.VerificationRequest.parse(project_id, request.get_json(silent=True))
        job = jobs.create_job(selection, user_id=current_user.id, remote_ip=request.remote_addr)
        return jsonify(success=True, job=_response(job)), 202
    except VerificationError as error:
        return jsonify(success=False, message=str(error)), error.status


@api_bp.route("/projects/<int:project_id>/encounter-set-verification-jobs/latest", methods=["GET"])
@login_required
def latest_encounter_set_verification_job(project_id):
    try:
        return jsonify(success=True, job=_response(jobs.latest_job(project_id, user_id=current_user.id)))
    except VerificationError as error:
        return jsonify(success=False, message=str(error)), error.status


@api_bp.route("/encounter-set-verification-jobs/<token>", methods=["GET"])
@login_required
def get_encounter_set_verification_job(token):
    try:
        return jsonify(success=True, job=_response(jobs.get_job(token, user_id=current_user.id)))
    except VerificationError as error:
        return jsonify(success=False, message=str(error)), error.status
