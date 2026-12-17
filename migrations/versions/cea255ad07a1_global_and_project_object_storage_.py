"""global_and_project_object_storage_foundation

Revision ID: cea255ad07a1
Revises: c4e1a7b9d203
Create Date: 2026-12-17 16:58:25.226953

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "cea255ad07a1"
down_revision: Union[str, Sequence[str], None] = "c4e1a7b9d203"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(conn, table_name: str) -> bool:
    return sa.inspect(conn).has_table(table_name)


def _has_column(conn, table_name: str, column_name: str) -> bool:
    if not _has_table(conn, table_name):
        return False
    return any(col["name"] == column_name for col in sa.inspect(conn).get_columns(table_name))


def _has_index(conn, index_name: str) -> bool:
    row = conn.execute(
        sa.text("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = :name"),
        {"name": index_name},
    ).first()
    return row is not None


def _has_constraint(conn, table_name: str, constraint_name: str) -> bool:
    row = conn.execute(
        sa.text(
            "SELECT 1 FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = current_schema() AND t.relname = :table AND c.conname = :name"
        ),
        {"table": table_name, "name": constraint_name},
    ).first()
    return row is not None


def _drop_constraint_if_exists(conn, table_name: str, constraint_name: str) -> None:
    if _has_constraint(conn, table_name, constraint_name):
        op.execute(sa.text(f'ALTER TABLE "{table_name}" DROP CONSTRAINT "{constraint_name}"'))


def _drop_index_if_exists(conn, index_name: str) -> None:
    if _has_index(conn, index_name):
        op.execute(sa.text(f'DROP INDEX "{index_name}"'))


def upgrade() -> None:
    """Upgrade schema for global + project-scoped object storage and generation-fenced sync outbox."""
    conn = op.get_bind()

    # 1. Evolve s3_configs from hospital-only to global + project scoped
    if _has_table(conn, "s3_configs"):
        _drop_constraint_if_exists(conn, "s3_configs", "uq_s3_config_hospital_name")
        _drop_index_if_exists(conn, "ix_s3_config_active_per_hospital")
        _drop_index_if_exists(conn, "ix_s3_configs_active")
        _drop_constraint_if_exists(conn, "s3_configs", "ck_s3_config_provider")

        op.alter_column("s3_configs", "hospital_id", existing_type=sa.Integer(), nullable=True)

        if not _has_column(conn, "s3_configs", "scope"):
            op.add_column(
                "s3_configs",
                sa.Column("scope", sa.String(length=20), nullable=False, server_default="global"),
            )
        if not _has_column(conn, "s3_configs", "project_id"):
            op.add_column(
                "s3_configs",
                sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="RESTRICT"), nullable=True),
            )
        if not _has_column(conn, "s3_configs", "is_default_global"):
            op.add_column(
                "s3_configs",
                sa.Column("is_default_global", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            )
        if not _has_column(conn, "s3_configs", "is_readable"):
            op.add_column(
                "s3_configs",
                sa.Column("is_readable", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            )
        if not _has_column(conn, "s3_configs", "allow_pinned_overwrites"):
            op.add_column(
                "s3_configs",
                sa.Column("allow_pinned_overwrites", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            )
        if not _has_column(conn, "s3_configs", "key_prefix"):
            op.add_column(
                "s3_configs",
                sa.Column("key_prefix", sa.String(length=120), nullable=False, server_default="eyeimgmgr"),
            )
        if not _has_column(conn, "s3_configs", "provider_account_id"):
            op.add_column(
                "s3_configs",
                sa.Column("provider_account_id", sa.String(length=128), nullable=True),
            )
        if not _has_column(conn, "s3_configs", "credentials_version"):
            op.add_column(
                "s3_configs",
                sa.Column("credentials_version", sa.Integer(), nullable=False, server_default="1"),
            )

        # Preflight normalization for any legacy dev/test rows
        conn.execute(sa.text("UPDATE s3_configs SET provider = 'other' WHERE provider = 'azure'"))
        conn.execute(sa.text("UPDATE s3_configs SET fallback_policy = 'always' WHERE fallback_policy IS NULL"))

        if not _has_constraint(conn, "s3_configs", "ck_s3_config_scope"):
            op.create_check_constraint("ck_s3_config_scope", "s3_configs", "scope IN ('global', 'project')")
        if not _has_constraint(conn, "s3_configs", "ck_s3_config_scope_owner"):
            op.create_check_constraint(
                "ck_s3_config_scope_owner",
                "s3_configs",
                "(scope = 'global' AND project_id IS NULL) OR (scope = 'project' AND project_id IS NOT NULL)",
            )
        if not _has_constraint(conn, "s3_configs", "ck_s3_config_default_global_only"):
            op.create_check_constraint(
                "ck_s3_config_default_global_only",
                "s3_configs",
                "NOT (is_default_global = TRUE AND (scope <> 'global' OR is_active = FALSE OR is_archived = TRUE))",
            )
        if not _has_constraint(conn, "s3_configs", "ck_s3_config_provider"):
            op.create_check_constraint(
                "ck_s3_config_provider",
                "s3_configs",
                "provider IN ('aws', 'gcp', 'r2', 'hetzner', 'minio', 'b2', 'spaces', 'other')",
            )

        if not _has_index(conn, "ix_s3_configs_scope"):
            op.create_index("ix_s3_configs_scope", "s3_configs", ["scope"], unique=False)
        if not _has_index(conn, "ix_s3_configs_project_id"):
            op.create_index("ix_s3_configs_project_id", "s3_configs", ["project_id"], unique=False)
        if not _has_index(conn, "ix_s3_config_default_global"):
            op.create_index(
                "ix_s3_config_default_global",
                "s3_configs",
                ["is_default_global"],
                unique=True,
                postgresql_where=sa.text("scope = 'global' AND is_default_global = TRUE"),
            )
        if not _has_index(conn, "ix_s3_config_global_name"):
            op.execute(
                sa.text(
                    "CREATE UNIQUE INDEX ix_s3_config_global_name ON s3_configs (lower(name)) "
                    "WHERE scope = 'global' AND is_archived = FALSE"
                )
            )
        if not _has_index(conn, "ix_s3_config_project_name"):
            op.execute(
                sa.text(
                    "CREATE UNIQUE INDEX ix_s3_config_project_name ON s3_configs (project_id, lower(name)) "
                    "WHERE scope = 'project' AND is_archived = FALSE"
                )
            )

    # 2. Create project_storage_configs & project_storage_config_events
    if not _has_table(conn, "project_storage_configs"):
        op.create_table(
            "project_storage_configs",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("s3_config_id", sa.Integer(), sa.ForeignKey("s3_configs.id", ondelete="RESTRICT"), nullable=True),
            sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("project_id", name="uq_project_storage_configs_project_id"),
        )
        op.create_index("ix_project_storage_configs_project_id", "project_storage_configs", ["project_id"], unique=True)
        op.create_index("ix_project_storage_configs_s3_config_id", "project_storage_configs", ["s3_config_id"], unique=False)
        op.create_index("ix_project_storage_configs_updated_by_id", "project_storage_configs", ["updated_by_id"], unique=False)

    if not _has_table(conn, "project_storage_config_events"):
        op.create_table(
            "project_storage_config_events",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("previous_s3_config_id", sa.Integer(), sa.ForeignKey("s3_configs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("new_s3_config_id", sa.Integer(), sa.ForeignKey("s3_configs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("changed_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("reason", sa.String(length=255), nullable=True),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_project_storage_config_events_project_id", "project_storage_config_events", ["project_id"], unique=False)
        op.create_index("ix_project_storage_config_events_changed_by_id", "project_storage_config_events", ["changed_by_id"], unique=False)
        op.create_index("ix_project_storage_config_events_changed_at", "project_storage_config_events", ["changed_at"], unique=False)
        op.create_index(
            "ix_project_storage_events_project_changed",
            "project_storage_config_events",
            ["project_id", "changed_at"],
            unique=False,
        )

    # 3. Media & split report model additions
    if _has_table(conn, "encounter_set_images"):
        if not _has_column(conn, "encounter_set_images", "s3_object_key_edited_thumbnail"):
            op.add_column(
                "encounter_set_images",
                sa.Column("s3_object_key_edited_thumbnail", sa.String(length=500), nullable=True),
            )
        if not _has_column(conn, "encounter_set_images", "s3_sync_generation"):
            op.add_column(
                "encounter_set_images",
                sa.Column("s3_sync_generation", sa.Integer(), nullable=False, server_default="0"),
            )

    for media_table in (
        "direct_image_uploads",
        "encounter_files",
        "encounter_file_pdfs",
        "encounter_set_attachments",
    ):
        if _has_table(conn, media_table) and not _has_column(conn, media_table, "s3_sync_generation"):
            op.add_column(
                media_table,
                sa.Column("s3_sync_generation", sa.Integer(), nullable=False, server_default="0"),
            )

    for report_table, idx_name in (
        ("diabetic_retinopathy_reports", "ix_dr_reports_s3_config_uuid"),
        ("glaucoma_reports", "ix_glaucoma_reports_s3_config_uuid"),
        ("amd_reports", "ix_amd_reports_s3_config_uuid"),
    ):
        if not _has_table(conn, report_table):
            continue
        if not _has_column(conn, report_table, "s3_config_id"):
            op.add_column(
                report_table,
                sa.Column("s3_config_id", sa.Integer(), sa.ForeignKey("s3_configs.id", ondelete="RESTRICT"), nullable=True),
            )
        if not _has_column(conn, report_table, "s3_object_key"):
            op.add_column(report_table, sa.Column("s3_object_key", sa.String(length=500), nullable=True))
        if not _has_column(conn, report_table, "s3_sync_generation"):
            op.add_column(
                report_table,
                sa.Column("s3_sync_generation", sa.Integer(), nullable=False, server_default="0"),
            )
        s3_idx = f"ix_{report_table}_s3_config_id"
        if not _has_index(conn, s3_idx):
            op.create_index(s3_idx, report_table, ["s3_config_id"], unique=False)
        if not _has_index(conn, idx_name):
            op.create_index(idx_name, report_table, ["s3_config_id", "uuid"], unique=False)

    # 4. Evolve s3_sync_status into generation-fenced transactional outbox
    if _has_table(conn, "s3_sync_status"):
        _drop_constraint_if_exists(conn, "s3_sync_status", "uq_s3_sync_file_variant")
        _drop_index_if_exists(conn, "uq_s3_sync_file_variant")

        op.alter_column("s3_sync_status", "file_id", existing_type=sa.Integer(), nullable=True)

        if not _has_column(conn, "s3_sync_status", "operation"):
            op.add_column(
                "s3_sync_status",
                sa.Column("operation", sa.String(length=20), nullable=False, server_default="upload"),
            )
        if not _has_column(conn, "s3_sync_status", "target_generation"):
            op.add_column(
                "s3_sync_status",
                sa.Column("target_generation", sa.Integer(), nullable=False, server_default="0"),
            )
        if not _has_column(conn, "s3_sync_status", "object_key"):
            op.add_column("s3_sync_status", sa.Column("object_key", sa.String(length=500), nullable=True))
        if not _has_column(conn, "s3_sync_status", "content_sha256"):
            op.add_column("s3_sync_status", sa.Column("content_sha256", sa.String(length=64), nullable=True))
        if not _has_column(conn, "s3_sync_status", "project_id"):
            op.add_column(
                "s3_sync_status",
                sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True),
            )

        if not _has_constraint(conn, "s3_sync_status", "ck_s3_sync_operation"):
            op.create_check_constraint("ck_s3_sync_operation", "s3_sync_status", "operation IN ('upload', 'delete')")
        if not _has_constraint(conn, "s3_sync_status", "ck_s3_sync_file_type"):
            op.create_check_constraint(
                "ck_s3_sync_file_type",
                "s3_sync_status",
                "file_type IN ('encounter_file', 'encounter_file_pdf', 'direct_upload', "
                "'encounter_set_image', 'encounter_set_attachment', 'dr_report', "
                "'glaucoma_report', 'amd_report', 'deleted_object')",
            )
        if not _has_index(conn, "ix_s3_sync_status_operation"):
            op.create_index("ix_s3_sync_status_operation", "s3_sync_status", ["operation"], unique=False)
        if not _has_index(conn, "ix_s3_sync_status_project"):
            op.create_index("ix_s3_sync_status_project", "s3_sync_status", ["project_id", "status"], unique=False)
        if not _has_index(conn, "ix_s3_sync_upload_unique"):
            op.create_index(
                "ix_s3_sync_upload_unique",
                "s3_sync_status",
                ["file_type", "file_id", "variant"],
                unique=True,
                postgresql_where=sa.text("operation = 'upload'"),
            )
        if not _has_index(conn, "ix_s3_sync_delete_pending_unique"):
            op.create_index(
                "ix_s3_sync_delete_pending_unique",
                "s3_sync_status",
                ["s3_config_id", "object_key"],
                unique=True,
                postgresql_where=sa.text("operation = 'delete' AND status IN ('pending', 'in_progress')"),
            )


def downgrade() -> None:
    """Revert Phase 1 global + project object storage schema additions."""
    conn = op.get_bind()

    # 4. Revert s3_sync_status
    if _has_table(conn, "s3_sync_status"):
        _drop_index_if_exists(conn, "ix_s3_sync_delete_pending_unique")
        _drop_index_if_exists(conn, "ix_s3_sync_upload_unique")
        _drop_index_if_exists(conn, "ix_s3_sync_status_project")
        _drop_index_if_exists(conn, "ix_s3_sync_status_operation")
        _drop_constraint_if_exists(conn, "s3_sync_status", "ck_s3_sync_file_type")
        _drop_constraint_if_exists(conn, "s3_sync_status", "ck_s3_sync_operation")

        conn.execute(sa.text("DELETE FROM s3_sync_status WHERE operation = 'delete' OR file_id IS NULL"))
        op.alter_column("s3_sync_status", "file_id", existing_type=sa.Integer(), nullable=False)

        for col in ("project_id", "content_sha256", "object_key", "target_generation", "operation"):
            if _has_column(conn, "s3_sync_status", col):
                op.drop_column("s3_sync_status", col)

        if not _has_constraint(conn, "s3_sync_status", "uq_s3_sync_file_variant"):
            op.create_unique_constraint(
                "uq_s3_sync_file_variant",
                "s3_sync_status",
                ["file_type", "file_id", "variant"],
            )

    # 3. Revert media & split report additions
    for report_table, idx_name in (
        ("amd_reports", "ix_amd_reports_s3_config_uuid"),
        ("glaucoma_reports", "ix_glaucoma_reports_s3_config_uuid"),
        ("diabetic_retinopathy_reports", "ix_dr_reports_s3_config_uuid"),
    ):
        if not _has_table(conn, report_table):
            continue
        _drop_index_if_exists(conn, idx_name)
        _drop_index_if_exists(conn, f"ix_{report_table}_s3_config_id")
        for col in ("s3_sync_generation", "s3_object_key", "s3_config_id"):
            if _has_column(conn, report_table, col):
                op.drop_column(report_table, col)

    for media_table in (
        "encounter_set_attachments",
        "encounter_file_pdfs",
        "encounter_files",
        "direct_image_uploads",
    ):
        if _has_table(conn, media_table) and _has_column(conn, media_table, "s3_sync_generation"):
            op.drop_column(media_table, "s3_sync_generation")

    if _has_table(conn, "encounter_set_images"):
        for col in ("s3_sync_generation", "s3_object_key_edited_thumbnail"):
            if _has_column(conn, "encounter_set_images", col):
                op.drop_column("encounter_set_images", col)

    # 2. Drop project storage tables
    if _has_table(conn, "project_storage_config_events"):
        op.drop_table("project_storage_config_events")
    if _has_table(conn, "project_storage_configs"):
        op.drop_table("project_storage_configs")

    # 1. Revert s3_configs
    if _has_table(conn, "s3_configs"):
        _drop_index_if_exists(conn, "ix_s3_config_project_name")
        _drop_index_if_exists(conn, "ix_s3_config_global_name")
        _drop_index_if_exists(conn, "ix_s3_config_default_global")
        _drop_index_if_exists(conn, "ix_s3_configs_project_id")
        _drop_index_if_exists(conn, "ix_s3_configs_scope")
        _drop_constraint_if_exists(conn, "s3_configs", "ck_s3_config_provider")
        _drop_constraint_if_exists(conn, "s3_configs", "ck_s3_config_default_global_only")
        _drop_constraint_if_exists(conn, "s3_configs", "ck_s3_config_scope_owner")
        _drop_constraint_if_exists(conn, "s3_configs", "ck_s3_config_scope")

        for col in (
            "credentials_version",
            "provider_account_id",
            "key_prefix",
            "allow_pinned_overwrites",
            "is_readable",
            "is_default_global",
            "project_id",
            "scope",
        ):
            if _has_column(conn, "s3_configs", col):
                op.drop_column("s3_configs", col)

        conn.execute(sa.text("DELETE FROM s3_configs WHERE hospital_id IS NULL"))
        op.alter_column("s3_configs", "hospital_id", existing_type=sa.Integer(), nullable=False)

        if not _has_constraint(conn, "s3_configs", "ck_s3_config_provider"):
            op.create_check_constraint(
                "ck_s3_config_provider",
                "s3_configs",
                "provider IN ('r2', 'hetzner', 'aws', 'gcp', 'azure', 'minio', 'other')",
            )
        if not _has_constraint(conn, "s3_configs", "uq_s3_config_hospital_name"):
            op.create_unique_constraint("uq_s3_config_hospital_name", "s3_configs", ["hospital_id", "name"])
        if not _has_index(conn, "ix_s3_config_active_per_hospital"):
            op.create_index(
                "ix_s3_config_active_per_hospital",
                "s3_configs",
                ["hospital_id"],
                unique=True,
                postgresql_where=sa.text("is_active = TRUE"),
            )
        if not _has_index(conn, "ix_s3_configs_active"):
            op.create_index(
                "ix_s3_configs_active",
                "s3_configs",
                ["hospital_id", "is_active"],
                unique=False,
                postgresql_where=sa.text("is_active = TRUE"),
            )
