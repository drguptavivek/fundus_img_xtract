"""add encounter exclusion requests

Revision ID: 6b7ebada2185
Revises: aac5cf96157b
Create Date: 2026-12-10 13:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "6b7ebada2185"
down_revision: Union[str, Sequence[str], None] = "aac5cf96157b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "encounter_exclusion_requests"


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("uuid", sa.String(36), nullable=False, unique=True),
            sa.Column("patient_encounter_id", sa.Integer(), nullable=False),
            sa.Column("encounter_uuid", sa.String(36), nullable=False),
            sa.Column("encounter_set_package_id", sa.Integer(), nullable=True),
            sa.Column("package_uuid", sa.String(36), nullable=True),
            sa.Column("project_id", sa.Integer(), nullable=True),
            sa.Column("lab_unit_id", sa.Integer(), nullable=True),
            sa.Column("role_slot", sa.String(16), nullable=True),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
            sa.Column("requested_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("reviewed_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("review_note", sa.Text(), nullable=True),
            sa.Column("exclusion_id", sa.Integer(), sa.ForeignKey("encounter_exclusions.id", ondelete="SET NULL"), nullable=True),
            sa.CheckConstraint("status IN ('pending','approved','declined')", name="ck_encounter_exclusion_requests_status"),
        )
    existing = {index["name"] for index in sa.inspect(bind).get_indexes(TABLE)}
    for column in ("patient_encounter_id", "encounter_set_package_id", "project_id", "lab_unit_id", "status", "requested_by_user_id"):
        name = f"ix_{TABLE}_{column}"
        if name not in existing:
            op.create_index(name, TABLE, [column])
    if "uq_encounter_exclusion_requests_pending_encounter" not in existing:
        op.create_index(
            "uq_encounter_exclusion_requests_pending_encounter",
            TABLE,
            ["patient_encounter_id"],
            unique=True,
            postgresql_where=sa.text("status = 'pending'"),
        )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        op.drop_table(TABLE)
