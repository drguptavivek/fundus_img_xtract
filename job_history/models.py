"""Archive snapshots deliberately have no cascading references to live records."""
from datetime import datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from auth.utils import utcnow
from models import Base


class ArchivedJob(Base):
    __tablename__ = "archived_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    original_job_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    token: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    job_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    items_snapshot: Mapped[list] = mapped_column(JSONB, nullable=False)
