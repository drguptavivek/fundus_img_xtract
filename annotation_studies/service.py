"""Access and write transactions for one assigned research read."""

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select

from .media import PinnedMedia, StudyMediaUnavailable, read_pinned_media
from .models import AnnotationStudy, StudyAssignment, StudyAttempt, StudyMedia, StudyRun, StudySubmission
from .protocol import SYNTHETIC_GLAUCOMA_V1, Answer, InvalidAnswers

PROTOCOL = SYNTHETIC_GLAUCOMA_V1
PROTOCOL_SHA256 = hashlib.sha256(
    json.dumps(asdict(PROTOCOL), sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


class StudyReadConflict(ValueError):
    """The submitted form no longer matches the active attempt."""


@dataclass(frozen=True)
class SubmissionReceipt:
    id: UUID
    submitted_at: datetime


@dataclass(frozen=True)
class StudyWorkspace:
    assignment_id: UUID
    version: int
    answers: dict[str, Answer]
    width: int
    height: int
    orientation: int
    receipt: SubmissionReceipt | None = None


def _assigned_read(db, *, actor, assignment_id, project_id, lock=False):
    statement = (
        select(StudyAttempt, StudyMedia, AnnotationStudy, StudyRun)
        .join(StudyAssignment, StudyAssignment.id == StudyAttempt.assignment_id)
        .join(StudyRun, StudyRun.id == StudyAssignment.run_id)
        .join(AnnotationStudy, AnnotationStudy.id == StudyRun.study_id)
        .join(StudyMedia, StudyMedia.id == StudyAssignment.media_id)
        .where(
            StudyAssignment.uuid == assignment_id,
            StudyAssignment.reader_id == actor.id,
            StudyMedia.study_id == AnnotationStudy.id,
            AnnotationStudy.project_id == project_id,
            StudyRun.protocol_version == PROTOCOL.version,
            StudyRun.protocol_sha256 == PROTOCOL_SHA256,
        )
    )
    if lock:
        statement = statement.with_for_update(of=StudyAttempt)

    row = db.execute(statement).one_or_none()
    if row is None:
        raise StudyMediaUnavailable()

    attempt, media, study, _run = row
    pixels = read_pinned_media(
        db, actor=actor, project_id=study.project_id, lab_unit_id=media.lab_unit_id,
        media=PinnedMedia(
            source_uuid=media.source_uuid, variant=media.variant, sha256=media.sha256,
            width=media.width, height=media.height, orientation=media.orientation,
        ),
        lock_scope=lock,
    )
    return attempt, media, pixels


def _workspace(assignment_id, attempt, media, submission):
    if submission is not None:
        return StudyWorkspace(
            assignment_id, submission.version, submission.answers, media.width, media.height,
            media.orientation, SubmissionReceipt(submission.uuid, submission.submitted_at),
        )
    return StudyWorkspace(
        assignment_id, attempt.version, attempt.draft_answers, media.width, media.height, media.orientation,
    )


def load_workspace(db, *, actor, assignment_id, project_id):
    attempt, media, _ = _assigned_read(db, actor=actor, assignment_id=assignment_id, project_id=project_id)
    return _workspace(assignment_id, attempt, media, db.get(StudySubmission, attempt.assignment_id))


def load_photo(db, *, actor, assignment_id, project_id):
    _, _, pixels = _assigned_read(db, actor=actor, assignment_id=assignment_id, project_id=project_id)
    return pixels


def save_draft(db, *, actor, assignment_id, project_id, expected_version, answers):
    attempt, media, _ = _assigned_read(db, actor=actor, assignment_id=assignment_id, project_id=project_id, lock=True)
    if expected_version != attempt.version or db.get(StudySubmission, attempt.assignment_id) is not None:
        raise StudyReadConflict("This reading changed. Reload it before saving again.")
    attempt.draft_answers = PROTOCOL.validate_answers(answers)
    attempt.version += 1
    return _workspace(assignment_id, attempt, media, None)


def submit_read(db, *, actor, assignment_id, project_id, expected_version, answers, idempotency_key):
    attempt, media, _ = _assigned_read(db, actor=actor, assignment_id=assignment_id, project_id=project_id, lock=True)
    existing = db.get(StudySubmission, attempt.assignment_id)
    if existing is not None:
        try:
            cleaned = PROTOCOL.validate_answers(answers, complete=True)
        except InvalidAnswers:
            cleaned = None
        if (
            idempotency_key == existing.idempotency_key
            and expected_version + 1 == existing.version
            and cleaned == existing.answers
        ):
            return _workspace(assignment_id, attempt, media, existing)
        raise StudyReadConflict("This reading has already been submitted.")
    if expected_version != attempt.version:
        raise StudyReadConflict("This reading changed. Reload it before submitting.")

    cleaned = PROTOCOL.validate_answers(answers, complete=True)
    if cleaned["gradability"] != "ungradable":
        raise InvalidAnswers({"gradability": "This pilot accepts only the ungradable branch."})

    submission = StudySubmission(
        attempt_id=attempt.assignment_id, version=attempt.version + 1,
        answers=cleaned, idempotency_key=idempotency_key,
    )
    db.add(submission)
    db.flush()
    return _workspace(assignment_id, attempt, media, submission)
