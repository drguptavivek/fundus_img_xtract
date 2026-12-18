"""Add per-image review fields for legacy ZIP verification.

Revision ID: 7b31ca2e4d06
Revises: f2b4d6a8c0e1
"""
from alembic import op
import sqlalchemy as sa


revision = "7b31ca2e4d06"
down_revision = "f2b4d6a8c0e1"
branch_labels = None
depends_on = None

TABLE = "encounter_files"
CONSTRAINTS = {
    "ck_encounter_file_referral": "referral_needed_or_positive_image IN ('yes','no','missing')",
    "ck_encounter_file_ungradable_reason": "NOT is_not_gradable OR NULLIF(BTRIM(not_gradable_reason), '') IS NOT NULL",
}


def upgrade():
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    for column in (
        sa.Column("referral_needed_or_positive_image", sa.String(16), server_default="missing", nullable=False),
        sa.Column("verifier_observation", sa.String(2000)),
        sa.Column("is_not_gradable", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("not_gradable_reason", sa.String(2000)),
    ):
        if column.name not in columns:
            op.add_column(TABLE, column)
    checks = {constraint["name"] for constraint in inspector.get_check_constraints(TABLE)}
    for name, condition in CONSTRAINTS.items():
        if name not in checks:
            op.create_check_constraint(name, TABLE, condition)


def downgrade():
    inspector = sa.inspect(op.get_bind())
    checks = {constraint["name"] for constraint in inspector.get_check_constraints(TABLE)}
    for name in CONSTRAINTS:
        if name in checks:
            op.drop_constraint(name, TABLE, type_="check")
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    for name in ("not_gradable_reason", "is_not_gradable", "verifier_observation", "referral_needed_or_positive_image"):
        if name in columns:
            op.drop_column(TABLE, name)
