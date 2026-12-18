import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text


def _load_migration():
    path = Path("migrations/versions/e7a1c3b5d9f2_move_remidio_self_heal_to_db_beat.py")
    spec = importlib.util.spec_from_file_location("remidio_self_heal_schedule_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _count(db, name):
    return db.execute(text("SELECT count(*) FROM celery_beat_schedules WHERE name=:n"), {"n": name}).scalar()


def test_self_heal_schedules_roundtrip_and_idempotent(db_session):
    migration = _load_migration()
    operations = Operations(MigrationContext.configure(db_session.connection()))
    with Operations.context(operations.migration_context):
        migration.upgrade()
        migration.upgrade()  # idempotent
        for item in migration.SCHEDULES:
            assert _count(db_session, item["name"]) == 1
        row = db_session.execute(
            text("SELECT schedule_type, crontab_minute, crontab_hour, crontab_day_of_week, enabled "
                 "FROM celery_beat_schedules WHERE name='remidio-api-audit-weekly'")
        ).one()
        assert tuple(row) == ("crontab", "5", "2", "0", True)
        prospective = db_session.execute(text(
            "SELECT crontab_minute, crontab_hour, enabled FROM celery_beat_schedules "
            "WHERE name='remidio-api-prospective-sync-minutely'"
        )).one()
        assert tuple(prospective) == ("*", "*", True)
        assert _count(db_session, migration.FORMER_PROSPECTIVE_NAME) == 0
        migration.downgrade()
        assert _count(db_session, migration.FORMER_PROSPECTIVE_NAME) == 1
        for item in migration.SCHEDULES:
            assert _count(db_session, item["name"]) == 0


def test_code_beat_schedule_no_longer_defines_self_heal_entries():
    source = Path("celery_app.py").read_text()
    assert 'beat_schedule["remidio-api-self-heal-daily"]' not in source
    assert 'beat_schedule["remidio-api-audit-weekly"]' not in source
    assert 'beat_schedule["remidio-api-prospective-sync-hourly"]' not in source
