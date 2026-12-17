"""ORM models for project-level cloud object storage bindings and audit events."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from auth.utils import utcnow
from db_base import Base

if TYPE_CHECKING:
    from models import Project, S3Config, User


class ProjectStorageConfig(Base):
    """Current forward-only cloud object storage binding for a Project.

    Absence of a row (or ``s3_config_id IS NULL``) means the project inherits
    the active default Global ``S3Config``.
    """

    __tablename__ = "project_storage_configs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    s3_config_id: Mapped[int | None] = mapped_column(
        ForeignKey("s3_configs.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    effective_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
    )
    updated_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
        nullable=False,
    )

    project: Mapped["Project"] = relationship("Project", foreign_keys=[project_id])
    s3_config: Mapped["S3Config | None"] = relationship("S3Config", foreign_keys=[s3_config_id])
    updated_by: Mapped["User | None"] = relationship("User", foreign_keys=[updated_by_id])


class ProjectStorageConfigEvent(Base):
    """Append-only audit history of project storage configuration changes."""

    __tablename__ = "project_storage_config_events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    previous_s3_config_id: Mapped[int | None] = mapped_column(
        ForeignKey("s3_configs.id", ondelete="SET NULL"),
        nullable=True,
    )
    new_s3_config_id: Mapped[int | None] = mapped_column(
        ForeignKey("s3_configs.id", ondelete="SET NULL"),
        nullable=True,
    )
    changed_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
        index=True,
    )
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    project: Mapped["Project"] = relationship("Project", foreign_keys=[project_id])
    previous_s3_config: Mapped["S3Config | None"] = relationship("S3Config", foreign_keys=[previous_s3_config_id])
    new_s3_config: Mapped["S3Config | None"] = relationship("S3Config", foreign_keys=[new_s3_config_id])
    changed_by: Mapped["User | None"] = relationship("User", foreign_keys=[changed_by_id])

    __table_args__ = (
        Index("ix_project_storage_events_project_changed", "project_id", "changed_at"),
    )
