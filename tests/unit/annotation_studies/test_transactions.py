from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from threading import Barrier, Event
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import delete, event, inspect, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from annotation_studies.models import StudyAssignment, StudyAttempt, StudySubmission
from annotation_studies.service import submit_read
from data_authorization.models import ProjectRoleGrant
from models import PatientEncounters, User

from .conftest import create_source
from .test_read import _provision_study


@pytest.fixture
def committed_attempt(test_engine, core_test_data, tmp_path, monkeypatch):
    # This test requires independent commits instead of the shared rollback fixture.
    session = sessionmaker(bind=test_engine, expire_on_commit=False)
    with session.begin() as db:
        source_fixture = create_source(db, core_test_data, tmp_path, monkeypatch)
        _, source, grant, mapping, project, other_project, *_ = source_fixture
        reader, peer, first, second, study, media, run = _provision_study(db, source_fixture)
        encounter = db.get(PatientEncounters, source.patient_encounter_id)
    try:
        yield session, first, reader.id, project.id, grant.id
    finally:
        with session.begin() as db:
            ids = (first.id, second.id)
            db.execute(delete(StudySubmission).where(StudySubmission.attempt_id.in_(ids)))
            db.execute(delete(StudyAttempt).where(StudyAttempt.assignment_id.in_(ids)))
            db.execute(delete(StudyAssignment).where(StudyAssignment.id.in_(ids)))
            for tier in ((media, run, source, mapping), (study, encounter), (project, other_project, reader, peer)):
                for row in tier:
                    db.delete(row)
                db.flush()


def test_competing_submissions_return_one_receipt_and_hold_scope(committed_attempt):
    session, assignment, reader_id, project_id, grant_id = committed_attempt
    first_holds_scope = Event()
    release_first = Event()
    second_reaches_lock = Barrier(2)
    key = uuid4()

    def submit(db):
        return submit_read(
            db, actor=db.get(User, reader_id), assignment_id=assignment.uuid, project_id=project_id,
            expected_version=0, answers={"gradability": "ungradable", "ungradable_reasons": ["blur"]},
            idempotency_key=key,
        ).receipt.id

    def first():
        with session.begin() as db:
            receipt = submit(db)
            first_holds_scope.set()
            assert release_first.wait(10)
            return receipt

    def second():
        with session.begin() as db:
            @event.listens_for(db.connection(), "before_cursor_execute")
            def at_lock(conn, cursor, statement, parameters, context, executemany):
                if "FOR UPDATE OF annotation_study_attempts" in statement:
                    second_reaches_lock.wait(10)
            return submit(db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_result = pool.submit(first)
        try:
            assert first_holds_scope.wait(10)
            with pytest.raises(OperationalError) as lock_error, session.begin() as db:
                db.execute(select(ProjectRoleGrant.id).where(ProjectRoleGrant.id == grant_id).with_for_update(nowait=True))
            assert lock_error.value.orig.pgcode == "55P03"
            second_result = pool.submit(second)
            second_reaches_lock.wait(10)
        finally:
            release_first.set()

        assert first_result.result(timeout=10) == second_result.result(timeout=10)

    with session.begin() as db:
        assert len(db.scalars(select(StudySubmission).where(StudySubmission.attempt_id == assignment.id)).all()) == 1


def test_annotation_schema_upgrade_downgrade_and_repeat(test_engine):
    migration = import_module("migrations.versions.9378dc3e8239_add_isolated_annotation_study_reads")
    with test_engine.connect() as connection, connection.begin() as transaction:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            migration.downgrade()
            assert not set(migration._TABLES).intersection(inspect(connection).get_table_names())
            migration.upgrade()
            migration.upgrade()
            assert set(migration._TABLES).issubset(inspect(connection).get_table_names())
        transaction.rollback()
