"""Schedule Remidio API minute pulls and DB-backed daily and weekly audits.

Revision ID: e7a1c3b5d9f2
Revises: cea255ad07a1
Create Date: 2026-12-18
"""

from alembic import op
from sqlalchemy import inspect, text


revision = "e7a1c3b5d9f2"
down_revision = "cea255ad07a1"
branch_labels = None
depends_on = None

SCHEDULE_TABLE = "celery_beat_schedules"
FORMER_PROSPECTIVE_NAME = "Remidio API Prospective Sync Hourly IST Business Hours"
PROSPECTIVE_NAME = "remidio-api-prospective-sync-minutely"

# Times are UTC (CELERY_TIMEZONE defaults to UTC) and match the previous code entries.
SCHEDULES = (
    {
        "name": PROSPECTIVE_NAME,
        "task_name": "celery_tasks.tasks.remidio_tasks.queue_remidio_api_prospective_project_syncs_task",
        "queue": "screening_intake",
        "minute": "*",
        "hour": "*",
        "day_of_week": "*",
    },
    {
        "name": "remidio-api-self-heal-daily",
        "task_name": "celery_tasks.tasks.remidio_tasks.queue_remidio_api_daily_self_heal_task",
        "minute": "35",
        "hour": "1",
        "day_of_week": "*",
    },
    {
        "name": "remidio-api-audit-weekly",
        "task_name": "celery_tasks.tasks.remidio_tasks.queue_remidio_api_weekly_audit_task",
        "minute": "5",
        "hour": "2",
        "day_of_week": "0",
    },
)


def _has_schedule_table() -> bool:
    return SCHEDULE_TABLE in inspect(op.get_bind()).get_table_names()


def upgrade():
    if not _has_schedule_table():
        return
    bind = op.get_bind()
    bind.execute(
        text(f"""
            UPDATE {SCHEDULE_TABLE}
            SET name = :new_name, crontab_minute = '*', crontab_hour = '*', queue = 'screening_intake',
                enabled = true, updated_at = NOW()
            WHERE name = :old_name AND NOT EXISTS (
                SELECT 1 FROM {SCHEDULE_TABLE} WHERE name = :new_name
            )
        """),
        {"old_name": FORMER_PROSPECTIVE_NAME, "new_name": PROSPECTIVE_NAME},
    )
    bind.execute(text(f"DELETE FROM {SCHEDULE_TABLE} WHERE name = :name"), {"name": FORMER_PROSPECTIVE_NAME})
    for item in SCHEDULES:
        bind.execute(
            text(
                f"""
                INSERT INTO {SCHEDULE_TABLE}
                    (name, task_name, queue, enabled, schedule_type,
                     crontab_minute, crontab_hour, crontab_day_of_week,
                     crontab_day_of_month, crontab_month_of_year,
                     interval_seconds, created_at, updated_at)
                VALUES
                    (:name, :task_name, :queue, true, 'crontab',
                     :minute, :hour, :day_of_week, '*', '*', NULL, NOW(), NOW())
                ON CONFLICT (name) DO NOTHING
                """
            ),
            {"queue": "maintenance", **item},
        )


def downgrade():
    if not _has_schedule_table():
        return
    bind = op.get_bind()
    bind.execute(
        text(f"""
            UPDATE {SCHEDULE_TABLE}
            SET name = :old_name, crontab_minute = '30', crontab_hour = '2-13', queue = 'maintenance', updated_at = NOW()
            WHERE name = :new_name AND NOT EXISTS (
                SELECT 1 FROM {SCHEDULE_TABLE} WHERE name = :old_name
            )
        """),
        {"old_name": FORMER_PROSPECTIVE_NAME, "new_name": PROSPECTIVE_NAME},
    )
    for item in SCHEDULES:
        bind.execute(text(f"DELETE FROM {SCHEDULE_TABLE} WHERE name = :name"), {"name": item["name"]})
