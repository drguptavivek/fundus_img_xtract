import re
from dataclasses import asdict
from uuid import uuid4

import pytest
from flask import g
from sqlalchemy import select

from annotation_studies.media import pin_media
from annotation_studies.models import (
    AnnotationStudy, StudyAssignment, StudyAttempt, StudyMedia, StudyRun, StudySubmission,
)
from annotation_studies.service import PROTOCOL, PROTOCOL_SHA256
from data_authorization.models import LAB_UNIT_SCOPE, ProjectRoleGrant
from models import Consensus, Grade, GradingTask, IntraRaterGrade, IntraRaterTask, User


def _provision_study(db_session, source_fixture):
    scope, source, grant, *_, directory = source_fixture
    reader = scope["actor"]
    study = AnnotationStudy(project_id=scope["project_id"], name="P02 synthetic short read")
    db_session.add(study)
    db_session.flush()
    pinned = pin_media(db_session, **scope, source_uuid=source.uuid, variant="orig")
    media = StudyMedia(study_id=study.id, lab_unit_id=scope["lab_unit_id"], **asdict(pinned))
    run = StudyRun(study_id=study.id, protocol_version=PROTOCOL.version, protocol_sha256=PROTOCOL_SHA256)
    peer = User(username="study_peer", password_hash="x", roles=reader.roles, lab_units=reader.lab_units)
    db_session.add_all([media, run, peer])
    db_session.flush()
    db_session.add(ProjectRoleGrant(
        project_id=study.project_id, user_id=peer.id, role_id=grant.role_id,
        scope_type=LAB_UNIT_SCOPE, lab_unit_id=media.lab_unit_id,
    ))
    first, second = (
        StudyAssignment(run_id=run.id, reader_id=actor.id, media_id=media.id)
        for actor in (reader, peer)
    )
    db_session.add_all([first, second])
    db_session.flush()
    db_session.add_all([StudyAttempt(assignment_id=first.id), StudyAttempt(assignment_id=second.id)])
    db_session.flush()
    return reader, peer, first, second, study, media, run


@pytest.fixture
def study_read(app, db_session, source_fixture):
    reader, peer, first, second, study, _, _ = _provision_study(db_session, source_fixture)
    _, source, grant, *_, directory = source_fixture
    app.config.update(ANNOTATION_STUDIES_SYNTHETIC_PROJECT_ID=study.project_id, WTF_CSRF_ENABLED=True)
    return (
        f"/annotation-studies/assignments/{first.uuid}",
        f"/annotation-studies/assignments/{second.uuid}",
        reader, peer, grant, (directory / source.original_filename).read_bytes(),
    )


def _signed_client(app, user):
    # The shared test app context outlives a request. Clear its previous actor.
    g.pop("_login_user", None)
    g.pop("csrf_token", None)
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user.id)
        session["_fresh"] = True
    return client


def _token(response):
    return re.search(rb'name="csrf_token" value="([^"]+)"', response.data)[1].decode()


def _clinical_snapshot(db):
    return [
        db.execute(select(*model.__table__.columns).order_by(model.id)).all()
        for model in (Grade, Consensus, GradingTask, IntraRaterTask, IntraRaterGrade)
    ]


def test_p02_read_submit_replay_and_reauthorize(app, db_session, study_read):
    page, peer_page, reader, peer, grant, photo = study_read
    api = "/api" + page
    before = _clinical_snapshot(db_session)
    client = _signed_client(app, reader)
    full = client.get(page)
    assert full.status_code == 200
    assert b"Synthetic fundus photograph" in full.data
    shot = client.get(api + "/photo")
    assert shot.data == photo and shot.mimetype == "image/jpeg"
    assert shot.headers["Cache-Control"] == "private, no-store"
    fragment = client.get(api, headers={"HX-Request": "true"})
    assert fragment.status_code == 200 and b"<!DOCTYPE" not in fragment.data
    headers = {"X-CSRFToken": _token(fragment)}
    assert client.get(api).json["version"] == 0

    answers = {"gradability": "ungradable", "ungradable_reasons": ["blur"]}
    body = {"version": 0, "answers": answers}
    assert client.put(api + "/draft", json=body).status_code == 400
    assert client.put(api + "/draft", json=body, headers=headers).json["version"] == 1
    resumed = _signed_client(app, reader)
    assert resumed.get(api).json["answers"] == answers
    assert b'id="ungradable_reasons-blur"' in resumed.get(page).data
    assert client.put(api + "/draft", json=body, headers=headers).status_code == 409

    key = str(uuid4())
    missing = client.post(api + "/submission", headers=headers, json={
        "version": 1, "answers": {"gradability": "ungradable"}, "idempotency_key": key,
    })
    assert missing.status_code == 422 and "ungradable_reasons" in missing.json["errors"]
    assert db_session.scalar(select(StudySubmission)) is None
    valid = {"version": 1, "answers": answers, "idempotency_key": key}
    sent = client.post(api + "/submission", headers=headers, json=valid)
    assert sent.status_code == 200 and sent.json["receipt"]["id"]
    assert client.post(api + "/submission", headers=headers, json=valid).json == sent.json
    assert client.post(api + "/submission", headers=headers, json=valid | {"version": 0}).status_code == 409
    assert client.post(api + "/submission", headers=headers, json=valid | {
        "answers": answers | {"ungradable_reasons": ["artefact"]},
    }).status_code == 409
    assert client.put(api + "/draft", json=body | {"version": 1}, headers=headers).status_code == 409
    assert len(db_session.scalars(select(StudySubmission)).all()) == 1

    other = _signed_client(app, peer)
    assert other.get("/api" + peer_page).json["answers"] == {}
    assert other.get(api).status_code == 404
    assert other.get(api + "/photo").status_code == 404
    peer_headers = {"X-CSRFToken": _token(other.get(peer_page))}
    assert other.post(api + "/submission", json=valid, headers=peer_headers).status_code == 404

    g.pop("_login_user", None)
    g.pop("csrf_token", None)
    grant.active = False
    db_session.flush()
    assert client.get(page).status_code == 404
    assert client.get(api + "/photo").status_code == 404
    assert client.post(api + "/submission", headers=headers, json=valid).status_code == 404
    assert _clinical_snapshot(db_session) == before


def test_htmx_branch_error_and_lock(app, study_read):
    page, _, reader, *_ = study_read
    api = "/api" + page
    client = _signed_client(app, reader)
    headers = {"HX-Request": "true"}
    start = client.get(api, headers=headers)
    values = {"csrf_token": _token(start), "version": "0", "gradability": "ungradable"}
    reason = client.put(api + "/draft", headers=headers, data=values)
    assert reason.status_code == 200
    assert b'id="ungradable_reasons-blur"' in reason.data
    assert b"<img" not in reason.data
    fields = values | {"version": "1", "idempotency_key": str(uuid4())}
    invalid = client.post(api + "/submission", headers=headers, data=fields)
    assert invalid.status_code == 422
    assert b'id="ungradable_reasons-error"' in invalid.data
    completed = client.post(api + "/submission", headers=headers, data=fields | {"ungradable_reasons": "blur"})
    assert completed.status_code == 200 and b"Reading submitted." in completed.data
    assert b"<form" not in completed.data


def test_workspace_defaults_to_disabled(app, study_read):
    page, _, reader, *_ = study_read
    app.config["ANNOTATION_STUDIES_SYNTHETIC_PROJECT_ID"] = None
    client = _signed_client(app, reader)
    assert client.get(page).status_code == 404
    assert client.get("/api" + page + "/photo").status_code == 404


def test_workspace_denies_assignment_outside_configured_project(app, study_read):
    page, _, reader, *_ = study_read
    app.config["ANNOTATION_STUDIES_SYNTHETIC_PROJECT_ID"] += 1
    client = _signed_client(app, reader)
    assert client.get(page).status_code == 404
    assert client.get("/api" + page + "/photo").status_code == 404
