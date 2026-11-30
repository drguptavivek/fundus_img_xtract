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


@pytest.mark.parametrize("member", ["project/.git/objects/pack/data", "project/apps/mobile/.git/objects/data", "project/apps/mobile/build/output", "project/web/node_modules/lib/data", "project/.venv/bin/python", "project/.beads/dolt/data", "project/scratchpad/dump.sql"])
def test_app_backup_excludes_heavy_and_runtime_paths(member):
    assert backup_db.is_app_backup_excluded(member, "project")


def test_app_backup_keeps_source_and_tracked_beads_export():
    assert not backup_db.is_app_backup_excluded("project/app.py", "project")
    assert not backup_db.is_app_backup_excluded("project/apps/mobile/lib/main.dart", "project")
    assert not backup_db.is_app_backup_excluded("project/.beads/issues.jsonl", "project")



def test_source_only_archive_omits_media_data_history_and_secrets(tmp_path, monkeypatch):
    repo = tmp_path / "project"
    source = repo / "scripts"
    source.mkdir(parents=True)
    (repo / "app.py").write_text("pass")
    (source / "schema.sql").write_text("-- required source migration")
    for name in ["export.xlsx", "model.onnx", "test_backup.sql", "deploy.secrets.env"]:
        (repo / name).write_text("excluded")
    for folder in [".git/objects", "apps/mobile/build", "web/node_modules", "files"]:
        path = repo / folder
        path.mkdir(parents=True)
        (path / "data").write_text("excluded")
    (repo / "files" / "patient.jpg").write_bytes(b"clinical image")
    (repo / "files" / "report.pdf").write_bytes(b"clinical PDF")
    static = repo / "static"
    static.mkdir()
    (static / "logo.png").write_bytes(b"application logo")
    (static / "favicon.png").write_bytes(b"application icon")
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(backup_db, "__file__", str(source / "backup_db.py"))
    result = backup_db.create_app_backup(output, "20261130_000100", include_env=False, source_only=True)
    import tarfile
    with tarfile.open(result) as archive:
        members = set(archive.getnames())
    assert "project/app.py" in members
    assert "project/scripts/schema.sql" in members
    assert "project/static/logo.png" in members
    assert "project/static/favicon.png" in members
    assert not any(name.endswith(("patient.jpg", "report.pdf", "export.xlsx", "model.onnx", "test_backup.sql", "deploy.secrets.env", "/data")) for name in members)
