"""add remark to Remidio API routes

Revision ID: c4e1a7b9d203
Revises: 6b7ebada2185
Create Date: 2026-12-11 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c4e1a7b9d203"
down_revision: Union[str, Sequence[str], None] = "6b7ebada2185"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "project_upload_profile_remidio_api_bindings"
COLUMN = "remark"


def _has_column(bind) -> bool:
    inspector = sa.inspect(bind)
    if not inspector.has_table(TABLE):
        return False
    return any(column["name"] == COLUMN for column in inspector.get_columns(TABLE))


def upgrade() -> None:
    bind = op.get_bind()
    if sa.inspect(bind).has_table(TABLE) and not _has_column(bind):
        op.add_column(TABLE, sa.Column(COLUMN, sa.String(100), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if _has_column(bind):
        op.drop_column(TABLE, COLUMN)
