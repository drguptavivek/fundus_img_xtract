"""JSON and HTMX transport for the synthetic annotation read."""

from dataclasses import asdict
from uuid import UUID, uuid4

from flask import Blueprint, Response, abort, current_app, jsonify, make_response, render_template, request, url_for
from flask_login import current_user, login_required

from annotation_studies.media import StudyMediaUnavailable
from annotation_studies.protocol import InvalidAnswers
from annotation_studies.service import PROTOCOL, StudyReadConflict, load_photo, load_workspace, save_draft, submit_read
from db_transaction_manager import transaction_scope

from . import api_bp

study_read_pages = Blueprint("annotation_study_pages", __name__)
_PATH = "/annotation-studies/assignments/<uuid:assignment_id>"


def _private(value, status=200):
    response = make_response(value, status)
    response.headers["Cache-Control"] = "private, no-store"
    response.vary.add("HX-Request")
    return response


def _synthetic_project():
    try:
        project_id = int(current_app.config.get("ANNOTATION_STUDIES_SYNTHETIC_PROJECT_ID"))
    except (TypeError, ValueError):
        abort(404)
    if project_id <= 0:
        abort(404)
    return project_id


def _htmx():
    return request.headers.get("HX-Request") == "true"


def _display(workspace, *, template="_questionnaire.html", answers=None, version=None, key=None, errors=None, status=200):
    answers = workspace.answers if answers is None else answers
    return _private(render_template(
        f"annotation_studies/{template}",
        workspace=workspace, protocol=PROTOCOL, questions=PROTOCOL.visible_questions(answers), answers=answers,
        version=workspace.version if version is None else version, key=key or uuid4(), errors=errors or {},
    ), status)


@study_read_pages.get(_PATH)
@login_required
def annotation_study_read(assignment_id):
    project_id = _synthetic_project()
    try:
        with transaction_scope() as db:
            workspace = load_workspace(db, actor=current_user, assignment_id=assignment_id, project_id=project_id)
    except StudyMediaUnavailable:
        abort(404)
    return _display(workspace, template="read.html")


@api_bp.get(_PATH)
@login_required
def annotation_study_workspace(assignment_id):
    project_id = _synthetic_project()
    try:
        with transaction_scope() as db:
            workspace = load_workspace(db, actor=current_user, assignment_id=assignment_id, project_id=project_id)
    except StudyMediaUnavailable:
        abort(404)
    if _htmx():
        return _display(workspace)
    payload = asdict(workspace)
    payload["protocol"] = asdict(PROTOCOL)
    payload["photo_url"] = url_for("fundus_api.annotation_study_photo", assignment_id=assignment_id)
    return _private(jsonify(payload))


@api_bp.get(_PATH + "/photo")
@login_required
def annotation_study_photo(assignment_id):
    project_id = _synthetic_project()
    try:
        with transaction_scope() as db:
            photo = load_photo(db, actor=current_user, assignment_id=assignment_id, project_id=project_id)
    except StudyMediaUnavailable:
        abort(404)
    mimetype = "image/png" if photo.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
    response = _private(Response(photo, mimetype=mimetype))
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _parse_answers():
    if _htmx() and request.mimetype == "application/x-www-form-urlencoded":
        fields = request.form
        answers = {}
        for question in PROTOCOL.questions:
            if question.response_type == "multiple":
                if fields.getlist(question.id):
                    answers[question.id] = fields.getlist(question.id)
            elif fields.get(question.id):
                answers[question.id] = fields[question.id]
        visible = {question.id for question in PROTOCOL.visible_questions(answers)}
        return int(fields.get("version", "")), {key: value for key, value in answers.items() if key in visible}, fields.get("idempotency_key")
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ValueError
    return payload.get("version"), payload.get("answers"), payload.get("idempotency_key")


def _write(assignment_id, *, submit):
    project_id = _synthetic_project()
    try:
        version, answers, key = _parse_answers()
        if type(version) is not int or not 0 <= version < 2**31 - 1 or not isinstance(answers, dict):
            raise ValueError
        idempotency_key = UUID(key) if submit else None
    except (ValueError, TypeError, AttributeError):
        return _private(jsonify(error="A version, answers object and, for submission, a UUID key are required."), 422)

    try:
        with transaction_scope() as db:
            arguments = dict(actor=current_user, assignment_id=assignment_id, project_id=project_id, expected_version=version, answers=answers)
            if submit:
                workspace = submit_read(db, **arguments, idempotency_key=idempotency_key)
            else:
                workspace = save_draft(db, **arguments)
    except StudyMediaUnavailable:
        abort(404)
    except (InvalidAnswers, StudyReadConflict) as exc:
        status = 422 if isinstance(exc, InvalidAnswers) else 409
        errors = exc.errors if isinstance(exc, InvalidAnswers) else {"attempt": str(exc)}
        if not _htmx():
            return _private(jsonify(errors=errors), status)
        with transaction_scope() as db:
            try:
                workspace = load_workspace(db, actor=current_user, assignment_id=assignment_id, project_id=project_id)
            except StudyMediaUnavailable:
                abort(404)
        return _display(workspace, answers=answers, version=version, key=key, errors=errors, status=status)

    if _htmx():
        return _display(workspace)
    return _private(jsonify(asdict(workspace)))


@api_bp.put(_PATH + "/draft")
@login_required
def annotation_study_draft(assignment_id):
    return _write(assignment_id, submit=False)


@api_bp.post(_PATH + "/submission")
@login_required
def annotation_study_submit(assignment_id):
    return _write(assignment_id, submit=True)
