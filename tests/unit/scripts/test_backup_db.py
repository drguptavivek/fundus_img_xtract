import subprocess
import time

import pytest

from scripts import backup_db


def test_report_progress_shows_elapsed_time_and_output_size(tmp_path, capsys):
    output_path = tmp_path / "dump.sql"
    output_path.write_bytes(b"x" * 2048)

    with backup_db.report_progress("SQL dump", output_path, interval=0.01):
        time.sleep(0.03)

    output = capsys.readouterr().out
    assert "SQL dump: still running" in output
    assert "output 2.0 KiB" in output


def test_database_backup_removes_partial_files_when_interrupted(
    tmp_path, monkeypatch, capsys
):
    timestamp = "20261028_120000"
    sql_path = tmp_path / f"backup_{timestamp}_db.sql"
    tar_path = tmp_path / f"backup_{timestamp}_db.tar.gz"

    def interrupt_dump(*_args, **_kwargs):
        sql_path.write_text("partial dump")
        tar_path.write_text("partial archive")
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", interrupt_dump)

    with pytest.raises(KeyboardInterrupt):
        backup_db.create_postgresql_backup(tmp_path, timestamp)

    assert not sql_path.exists()
    assert not tar_path.exists()
    assert "removing partial database files" in capsys.readouterr().out


def test_app_backup_removes_partial_archive_when_interrupted(
    tmp_path, monkeypatch, capsys
):
    timestamp = "20261028_120000"
    tar_path = tmp_path / f"backup_{timestamp}_app.tar.gz"

    def interrupt_add(self, *_args, **_kwargs):
        tar_path.write_text("partial archive")
        raise KeyboardInterrupt

    monkeypatch.setattr(backup_db.tarfile.TarFile, "add", interrupt_add)

    with pytest.raises(KeyboardInterrupt):
        backup_db.create_app_backup(tmp_path, timestamp)

    assert not tar_path.exists()
    assert "removing partial app archive" in capsys.readouterr().out


@pytest.mark.parametrize("db_only", [False, True])
def test_backup_modes_write_checksums_for_exactly_the_requested_archives(tmp_path, monkeypatch, capsys, db_only):
    monkeypatch.setattr(backup_db.Path, "home", lambda: tmp_path)
    archives = []
    def database(directory, timestamp):
        path = directory / f"backup_{timestamp}_db.tar.gz"
        path.write_bytes(b"database archive")
        archives.append(path)
        return path
    def app(directory, timestamp):
        assert not db_only, "database-only mode must not archive app code"
        path = directory / f"backup_{timestamp}_app.tar.gz"
        path.write_bytes(b"app archive")
        archives.append(path)
        return path
    monkeypatch.setattr(backup_db, "create_postgresql_backup", database)
    monkeypatch.setattr(backup_db, "create_app_backup", app)
    backup_db.main(["--db-only"] if db_only else [])
    manifests = list((tmp_path / "backups").glob("*_checksums.md5"))
    assert len(manifests) == 1
    manifest = manifests[0].read_text()
    assert len(manifest.splitlines()) == (1 if db_only else 2)
    for archive in archives:
        assert f"{backup_db.compute_md5(archive)}  {archive.name}" in manifest
    assert "SUCCESS: Backup created!" in capsys.readouterr().out


def test_database_only_failure_exits_nonzero_without_app_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_db.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(backup_db, "create_postgresql_backup", lambda *args: None)
    def unexpected_app(*args):
        raise AssertionError("app backup must not run")
    monkeypatch.setattr(backup_db, "create_app_backup", unexpected_app)
    with pytest.raises(SystemExit) as error:
        backup_db.main(["--db-only"])
    assert error.value.code == 1
    assert not list((tmp_path / "backups").glob("*_checksums.md5"))
