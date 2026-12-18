"""Add DB-backed beat schedules for IITK self-heal/audit and WAI inference self-heal.

Revision ID: f2b4d6a8c0e1
Revises: e7a1c3b5d9f2
Create Date: 2026-12-18
"""

from alembic import op
from sqlalchemy import inspect, text


revision = "f2b4d6a8c0e1"
down_revision = "e7a1c3b5d9f2"
branch_labels = None
depends_on = None

SCHEDULE_TABLE = "celery_beat_schedules"
FORMER_PROSPECTIVE_NAME = "IITK API EncounterSet Sync Hourly IST Business Hours"
PROSPECTIVE_NAME = "iitk-api-prospective-sync-minutely"

# Times are UTC and staggered from the Remidio entries (01:35 daily, 02:05 Sunday).
SCHEDULES = (
    {
        "name": PROSPECTIVE_NAME,
        "task_name": "celery_tasks.tasks.iitk_tasks.queue_active_iitk_syncs_task",
        "queue": "screening_intake",
        "schedule_type": "crontab", "interval_seconds": None,
        "minute": "*", "hour": "*", "day_of_week": "*",
    },
    {
        "name": "iitk-api-self-heal-daily",
        "task_name": "celery_tasks.tasks.iitk_tasks.queue_iitk_daily_self_heal_task",
        "schedule_type": "crontab", "interval_seconds": None,
        "minute": "50", "hour": "1", "day_of_week": "*",
    },
    {
        "name": "iitk-api-audit-weekly",
        "task_name": "celery_tasks.tasks.iitk_tasks.queue_iitk_weekly_audit_task",
        "schedule_type": "crontab", "interval_seconds": None,
        "minute": "20", "hour": "2", "day_of_week": "0",
    },
    {
        "name": "wai-inference-self-heal",
        "task_name": "celery_tasks.tasks.wadhwani_tasks.run_wai_self_heal_task",
        "queue": "wadhwani",
        "schedule_type": "interval", "interval_seconds": 1200,
        "minute": None, "hour": None, "day_of_week": None,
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
        crontab = item["schedule_type"] == "crontab"
        bind.execute(
            text(
                f"""
                INSERT INTO {SCHEDULE_TABLE}
                    (name, task_name, queue, enabled, schedule_type, interval_seconds,
                     crontab_minute, crontab_hour, crontab_day_of_week,
                     crontab_day_of_month, crontab_month_of_year, created_at, updated_at)
                VALUES
                    (:name, :task_name, :queue, true, :schedule_type, :interval_seconds,
                     :minute, :hour, :day_of_week, :dom, :moy, NOW(), NOW())
                ON CONFLICT (name) DO NOTHING
                """
            ),
            {"queue": "maintenance", **item, "dom": "*" if crontab else None, "moy": "*" if crontab else None},
        )


def downgrade():
    if not _has_schedule_table():
        return
    bind = op.get_bind()
    bind.execute(
        text(f"""
            UPDATE {SCHEDULE_TABLE}
            SET name = :old_name, crontab_minute = '35', crontab_hour = '2-11', queue = 'maintenance', updated_at = NOW()
            WHERE name = :new_name AND NOT EXISTS (
                SELECT 1 FROM {SCHEDULE_TABLE} WHERE name = :old_name
            )
        """),
        {"old_name": FORMER_PROSPECTIVE_NAME, "new_name": PROSPECTIVE_NAME},
    )
    for item in SCHEDULES:
        bind.execute(text(f"DELETE FROM {SCHEDULE_TABLE} WHERE name = :name"), {"name": item["name"]})
