"""archive terminal job history

Revision ID: 1d2bc6a2f2cb
Revises: b7e8f9a01234
Create Date: 2026-12-04 13:15:15.417756

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '1d2bc6a2f2cb'
down_revision: Union[str, Sequence[str], None] = 'b7e8f9a01234'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("archived_jobs"):
        op.create_table(
            "archived_jobs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("original_job_id", sa.Integer(), nullable=False, unique=True),
            sa.Column("token", sa.String(), nullable=False, unique=True),
            sa.Column("archived_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("job_snapshot", postgresql.JSONB(), nullable=False),
            sa.Column("items_snapshot", postgresql.JSONB(), nullable=False),
        )
    indexes = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("archived_jobs")}
    if "ix_archived_jobs_archived_at" not in indexes:
        op.create_index("ix_archived_jobs_archived_at", "archived_jobs", ["archived_at"])


def downgrade() -> None:
    """Downgrade schema."""
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("archived_jobs"):
        return
    # Restore archived history before dropping its only copy. Refuse collisions
    # rather than overwrite unrelated live records.
    collision = bind.execute(sa.text("SELECT 1 FROM archived_jobs a JOIN jobs j ON j.id = a.original_job_id OR j.token = a.token WHERE j.token <> a.token OR j.id <> a.original_job_id LIMIT 1")).first()
    if collision:
        raise RuntimeError("Cannot restore archived jobs: original job ID collision")
    bind.execute(sa.text("INSERT INTO jobs SELECT (jsonb_populate_record(NULL::jobs, job_snapshot)).* FROM archived_jobs ON CONFLICT DO NOTHING"))
    collision = bind.execute(sa.text("SELECT 1 FROM archived_jobs a CROSS JOIN LATERAL jsonb_array_elements(a.items_snapshot) s JOIN job_items i ON i.id = (s->>'id')::integer WHERE i.job_id <> a.original_job_id LIMIT 1")).first()
    if collision:
        raise RuntimeError("Cannot restore archived jobs: original item ID collision")
    bind.execute(sa.text("INSERT INTO job_items SELECT (jsonb_populate_record(NULL::job_items, s)).* FROM archived_jobs a CROSS JOIN LATERAL jsonb_array_elements(a.items_snapshot) s WHERE true ON CONFLICT DO NOTHING"))
    bind.execute(sa.text("SELECT setval(pg_get_serial_sequence('jobs', 'id'), GREATEST(COALESCE((SELECT MAX(id) FROM jobs), 1), (SELECT last_value FROM jobs_id_seq)), true)"))
    bind.execute(sa.text("SELECT setval(pg_get_serial_sequence('job_items', 'id'), GREATEST(COALESCE((SELECT MAX(id) FROM job_items), 1), (SELECT last_value FROM job_items_id_seq)), true)"))
    op.drop_table("archived_jobs")
