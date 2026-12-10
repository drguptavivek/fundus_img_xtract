"""Archive of encounters excluded from the live system.

An exclusion moves a whole encounter tree (encounter, images, attachments,
packages, tasks, grades, consensus, annotations, submission history) out of
the live tables. Each removed row is kept verbatim as JSONB so the encounter
can be restored with its original ids. The archive deliberately has no
foreign keys into live records, so cascades can never reach it.
"""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from auth.utils import utcnow
from models import Base


class EncounterExclusion(Base):
    __tablename__ = "encounter_exclusions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), nullable=False, unique=True, default=lambda: str(uuid4()))
    original_encounter_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    original_encounter_uuid: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    lab_unit_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="excluded", server_default="excluded", index=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    excluded_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    excluded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    restored_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    row_counts_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    file_moves_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    __table_args__ = (
        CheckConstraint("status IN ('excluded','restored')", name="ck_encounter_exclusions_status"),
        Index(
            "uq_encounter_exclusions_active_encounter",
            "original_encounter_id",
            unique=True,
            postgresql_where=text("status = 'excluded'"),
        ),
    )


class EncounterExclusionRow(Base):
    __tablename__ = "encounter_exclusion_rows"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    exclusion_id: Mapped[int] = mapped_column(ForeignKey("encounter_exclusions.id", ondelete="CASCADE"), nullable=False, index=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    table_name: Mapped[str] = mapped_column(String(128), nullable=False)
    row_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    column_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    row_json: Mapped[dict] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        CheckConstraint("action IN ('deleted','nulled')", name="ck_encounter_exclusion_rows_action"),
        Index("ix_encounter_exclusion_rows_table_row", "table_name", "row_id"),
    )


class EncounterExclusionTombstone(Base):
    """A source record that must not be re-imported while its encounter is excluded."""

    __tablename__ = "encounter_exclusion_tombstones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    exclusion_id: Mapped[int] = mapped_column(ForeignKey("encounter_exclusions.id", ondelete="CASCADE"), nullable=False, index=True)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(255), nullable=False)

    __table_args__ = (
        UniqueConstraint("source_kind", "source_ref", name="uq_encounter_exclusion_tombstones_source"),
    )


class EncounterExclusionRequest(Base):
    """A grader's request that reviewers exclude the EncounterSet behind a grading set.

    Ids are plain integers, not foreign keys: approving the request archives the
    encounter and its packages, and the request must outlive them.
    """

    __tablename__ = "encounter_exclusion_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), nullable=False, unique=True, default=lambda: str(uuid4()))
    patient_encounter_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    encounter_uuid: Mapped[str] = mapped_column(String(36), nullable=False)
    encounter_set_package_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    package_uuid: Mapped[str | None] = mapped_column(String(36), nullable=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    lab_unit_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    role_slot: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending", index=True)
    requested_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    reviewed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    exclusion_id: Mapped[int | None] = mapped_column(ForeignKey("encounter_exclusions.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('pending','approved','declined')", name="ck_encounter_exclusion_requests_status"),
        Index(
            "uq_encounter_exclusion_requests_pending_encounter",
            "patient_encounter_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )
