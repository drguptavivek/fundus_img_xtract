"""Persistence for independent research reads."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from auth.utils import utcnow
from models import Base


class AnnotationStudy(Base):
    __tablename__ = "annotation_studies"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    name: Mapped[str] = mapped_column(String(120))


class StudyMedia(Base):
    __tablename__ = "annotation_study_media"
    __table_args__ = (
        UniqueConstraint("study_id", "source_uuid", "variant", "sha256", name="uq_study_media_pixels"),
        CheckConstraint("variant IN ('orig', 'edited')", name="ck_study_media_variant"),
        CheckConstraint("width > 0 AND height > 0 AND orientation BETWEEN 1 AND 8", name="ck_study_media_size"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    study_id: Mapped[int] = mapped_column(ForeignKey("annotation_studies.id"))
    lab_unit_id: Mapped[int] = mapped_column(ForeignKey("lab_units.id"))
    source_uuid: Mapped[str] = mapped_column(String(36))
    variant: Mapped[str] = mapped_column(String(6))
    sha256: Mapped[str] = mapped_column(String(64))
    width: Mapped[int]
    height: Mapped[int]
    orientation: Mapped[int]


class StudyRun(Base):
    __tablename__ = "annotation_study_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    study_id: Mapped[int] = mapped_column(ForeignKey("annotation_studies.id"))
    protocol_version: Mapped[str] = mapped_column(String(64))
    protocol_sha256: Mapped[str] = mapped_column(String(64))


class StudyAssignment(Base):
    __tablename__ = "annotation_study_assignments"
    __table_args__ = (
        UniqueConstraint("run_id", "media_id", "reader_id", name="uq_study_primary_reader"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[UUID] = mapped_column(default=uuid4, unique=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("annotation_study_runs.id"))
    media_id: Mapped[int] = mapped_column(ForeignKey("annotation_study_media.id"))
    reader_id: Mapped[int] = mapped_column(ForeignKey("users.id"))


class StudyAttempt(Base):
    __tablename__ = "annotation_study_attempts"
    __table_args__ = (CheckConstraint("version >= 0", name="ck_study_attempt_version"),)

    assignment_id: Mapped[int] = mapped_column(ForeignKey("annotation_study_assignments.id"), primary_key=True)
    version: Mapped[int] = mapped_column(default=0)
    draft_answers: Mapped[dict] = mapped_column(JSONB, default=dict)


class StudySubmission(Base):
    __tablename__ = "annotation_study_submissions"

    attempt_id: Mapped[int] = mapped_column(ForeignKey("annotation_study_attempts.assignment_id"), primary_key=True)
    uuid: Mapped[UUID] = mapped_column(default=uuid4, unique=True)
    version: Mapped[int]
    idempotency_key: Mapped[UUID]
    answers: Mapped[dict] = mapped_column(JSONB)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
