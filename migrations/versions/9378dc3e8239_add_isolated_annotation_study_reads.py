"""Add isolated annotation study reads."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "9378dc3e8239"
down_revision = "7b31ca2e4d06"
branch_labels = None
depends_on = None

_TABLES = (
    "annotation_studies", "annotation_study_media", "annotation_study_runs",
    "annotation_study_assignments", "annotation_study_attempts", "annotation_study_submissions",
)


def upgrade() -> None:
    op.create_table(
        "annotation_studies",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "annotation_study_media",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("study_id", sa.Integer(), sa.ForeignKey("annotation_studies.id"), nullable=False),
        sa.Column("lab_unit_id", sa.Integer(), sa.ForeignKey("lab_units.id"), nullable=False),
        sa.Column("source_uuid", sa.String(36), nullable=False),
        sa.Column("variant", sa.String(6), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("orientation", sa.Integer(), nullable=False),
        sa.UniqueConstraint("study_id", "source_uuid", "variant", "sha256", name="uq_study_media_pixels"),
        sa.CheckConstraint("variant IN ('orig', 'edited')", name="ck_study_media_variant"),
        sa.CheckConstraint("width > 0 AND height > 0 AND orientation BETWEEN 1 AND 8", name="ck_study_media_size"),
        if_not_exists=True,
    )
    op.create_table(
        "annotation_study_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("study_id", sa.Integer(), sa.ForeignKey("annotation_studies.id"), nullable=False),
        sa.Column("protocol_version", sa.String(64), nullable=False),
        sa.Column("protocol_sha256", sa.String(64), nullable=False),
        if_not_exists=True,
    )
    op.create_table(
        "annotation_study_assignments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.Uuid(), unique=True, nullable=False),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("annotation_study_runs.id"), nullable=False),
        sa.Column("media_id", sa.Integer(), sa.ForeignKey("annotation_study_media.id"), nullable=False),
        sa.Column("reader_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.UniqueConstraint("run_id", "media_id", "reader_id", name="uq_study_primary_reader"),
        if_not_exists=True,
    )
    op.create_table(
        "annotation_study_attempts",
        sa.Column("assignment_id", sa.Integer(), sa.ForeignKey("annotation_study_assignments.id"), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("draft_answers", JSONB(), nullable=False),
        sa.CheckConstraint("version >= 0", name="ck_study_attempt_version"),
        if_not_exists=True,
    )
    op.create_table(
        "annotation_study_submissions",
        sa.Column("attempt_id", sa.Integer(), sa.ForeignKey("annotation_study_attempts.assignment_id"), primary_key=True),
        sa.Column("uuid", sa.Uuid(), unique=True, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("answers", JSONB(), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    connection = op.get_bind()
    existing = set(sa.inspect(connection).get_table_names()).intersection(_TABLES)
    # Prevent a write between the emptiness check and dropping the tables.
    for name in _TABLES:
        if name in existing:
            connection.execute(sa.text(f'LOCK TABLE "{name}" IN ACCESS EXCLUSIVE MODE'))
    for metadata_table in existing:
        table = sa.table(metadata_table)
        if connection.scalar(sa.select(sa.literal(1)).select_from(table).limit(1)):
            raise RuntimeError("Annotation study records exist. Preserve them before downgrading.")
    for name in reversed(_TABLES):
        op.drop_table(name, if_exists=True)
