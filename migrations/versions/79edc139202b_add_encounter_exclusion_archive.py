"""add encounter exclusion archive

Revision ID: 79edc139202b
Revises: 1d2bc6a2f2cb
Create Date: 2026-12-10 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "79edc139202b"
down_revision: Union[str, Sequence[str], None] = "1d2bc6a2f2cb"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _indexes(table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("encounter_exclusions"):
        op.create_table(
            "encounter_exclusions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("uuid", sa.String(36), nullable=False, unique=True),
            sa.Column("original_encounter_id", sa.Integer(), nullable=False),
            sa.Column("original_encounter_uuid", sa.String(36), nullable=True),
            sa.Column("project_id", sa.Integer(), nullable=True),
            sa.Column("lab_unit_id", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(16), nullable=False, server_default="excluded"),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("excluded_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("excluded_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("restored_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("restored_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("row_counts_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
            sa.Column("file_moves_json", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
            sa.CheckConstraint("status IN ('excluded','restored')", name="ck_encounter_exclusions_status"),
        )
    existing = _indexes("encounter_exclusions")
    for name, cols in (
        ("ix_encounter_exclusions_original_encounter_id", ["original_encounter_id"]),
        ("ix_encounter_exclusions_original_encounter_uuid", ["original_encounter_uuid"]),
        ("ix_encounter_exclusions_project_id", ["project_id"]),
        ("ix_encounter_exclusions_lab_unit_id", ["lab_unit_id"]),
        ("ix_encounter_exclusions_status", ["status"]),
    ):
        if name not in existing:
            op.create_index(name, "encounter_exclusions", cols)
    if "uq_encounter_exclusions_active_encounter" not in existing:
        op.create_index(
            "uq_encounter_exclusions_active_encounter",
            "encounter_exclusions",
            ["original_encounter_id"],
            unique=True,
            postgresql_where=sa.text("status = 'excluded'"),
        )

    if not sa.inspect(op.get_bind()).has_table("encounter_exclusion_rows"):
        op.create_table(
            "encounter_exclusion_rows",
            sa.Column("id", sa.BigInteger(), primary_key=True),
            sa.Column("exclusion_id", sa.Integer(), sa.ForeignKey("encounter_exclusions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("ordinal", sa.Integer(), nullable=False),
            sa.Column("table_name", sa.String(128), nullable=False),
            sa.Column("row_id", sa.BigInteger(), nullable=False),
            sa.Column("action", sa.String(16), nullable=False),
            sa.Column("column_name", sa.String(128), nullable=True),
            sa.Column("row_json", postgresql.JSONB(), nullable=False),
            sa.CheckConstraint("action IN ('deleted','nulled')", name="ck_encounter_exclusion_rows_action"),
        )
    existing = _indexes("encounter_exclusion_rows")
    if "ix_encounter_exclusion_rows_exclusion_id" not in existing:
        op.create_index("ix_encounter_exclusion_rows_exclusion_id", "encounter_exclusion_rows", ["exclusion_id"])
    if "ix_encounter_exclusion_rows_table_row" not in existing:
        op.create_index("ix_encounter_exclusion_rows_table_row", "encounter_exclusion_rows", ["table_name", "row_id"])

    if not sa.inspect(op.get_bind()).has_table("encounter_exclusion_tombstones"):
        op.create_table(
            "encounter_exclusion_tombstones",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("exclusion_id", sa.Integer(), sa.ForeignKey("encounter_exclusions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("source_kind", sa.String(32), nullable=False),
            sa.Column("source_ref", sa.String(255), nullable=False),
            sa.UniqueConstraint("source_kind", "source_ref", name="uq_encounter_exclusion_tombstones_source"),
        )
    if "ix_encounter_exclusion_tombstones_exclusion_id" not in _indexes("encounter_exclusion_tombstones"):
        op.create_index("ix_encounter_exclusion_tombstones_exclusion_id", "encounter_exclusion_tombstones", ["exclusion_id"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("encounter_exclusions"):
        active = bind.execute(sa.text("SELECT 1 FROM encounter_exclusions WHERE status = 'excluded' LIMIT 1")).first()
        if active:
            # The archive is the only copy of excluded encounters. Restore them
            # through the application before downgrading.
            raise RuntimeError("Cannot drop encounter exclusion archive while encounters are excluded")
    for table in ("encounter_exclusion_tombstones", "encounter_exclusion_rows", "encounter_exclusions"):
        if sa.inspect(bind).has_table(table):
            op.drop_table(table)
