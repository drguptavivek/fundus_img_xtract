import json
import os
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import tarfile

import pytest

from backup_management import service, scheduler


@pytest.fixture
def backup_environment(tmp_path, monkeypatch):
    repo = tmp_path / "project"
    repo.mkdir()
    for name in service.CONFIG_FILES:
        (repo / name).write_text("SECRET=never-print-this-value\n")
    root = tmp_path / "backups" / "scheduled"
    calls = []
    def dump(directory, timestamp):
        calls.append(timestamp)
        path = directory / f"backup_{timestamp}_db.tar.gz"
        sql = ("-- test dump " + timestamp).encode()
        with tarfile.open(path, "w:gz") as archive:
            member = tarfile.TarInfo(f"backup_{timestamp}_db.sql")
            member.size = len(sql)
            archive.addfile(member, BytesIO(sql))
        return path
    monkeypatch.setattr(service, "create_postgresql_backup", dump)
    def app(directory, timestamp, **kwargs):
        path = directory / f"backup_{timestamp}_app.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            member = tarfile.TarInfo("project/app.py")
            member.size = 4
            archive.addfile(member, BytesIO(b"pass"))
        return path
    monkeypatch.setattr(service, "create_app_backup", app)
    return repo, root, calls


def test_verified_snapshot_contains_exact_configuration_and_private_hardlinked_tiers(backup_environment, capsys):
    repo, root, calls = backup_environment
    now = datetime(2026, 11, 30, 0, 1, tzinfo=timezone.utc)
    result = service.run_backup(repo, root, now=now)
    assert result["status"] == "success" and len(calls) == 1
    paths = [root / tier / period for tier, period in service.periods(now).items()]
    for path in paths:
        service.verify_bundle(path, repo, archives=True)
        assert path.stat().st_mode & 0o777 == 0o700
        for member in service.MEMBERS:
            assert (path / member).stat().st_mode & 0o777 == 0o600
    assert len({(path / "database.tar.gz").stat().st_ino for path in paths}) == 1
    with tarfile.open(paths[0] / "configuration.tar.gz") as archive:
        assert archive.getnames() == list(service.CONFIG_FILES)
        assert all(member.mode == 0o600 for member in archive)
    assert "never-print-this-value" not in capsys.readouterr().out
    assert service.run_backup(repo, root, now=now + timedelta(hours=1))["status"] == "success"
    assert len(calls) == 1


def test_period_promotions_preserve_first_snapshot_and_iso_year(backup_environment):
    repo, root, calls = backup_environment
    first = datetime(2026, 11, 30, 0, 1, tzinfo=timezone.utc)
    service.run_backup(repo, root, now=first)
    weekly = (root / "weekly" / "2026-W49" / "database.tar.gz").stat().st_ino
    yearly = (root / "yearly" / "2026" / "database.tar.gz").stat().st_ino
    service.run_backup(repo, root, now=datetime(2026, 12, 1, 0, 1, tzinfo=timezone.utc))
    assert len(calls) == 2
    assert (root / "monthly" / "2026-12").exists()
    assert (root / "weekly" / "2026-W49" / "database.tar.gz").stat().st_ino == weekly
    assert (root / "yearly" / "2026" / "database.tar.gz").stat().st_ino == yearly
    assert service.periods(datetime(2021, 1, 1, tzinfo=timezone.utc))["weekly"] == "2020-W53"


def test_backup_failure_never_prunes_previous_sets_and_cleans_staging(backup_environment, monkeypatch):
    repo, root, _ = backup_environment
    service.run_backup(repo, root, now=datetime(2022, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(service, "create_postgresql_backup", lambda *args: None)
    with pytest.raises(service.BackupError):
        service.run_backup(repo, root, now=datetime(2026, 11, 30, tzinfo=timezone.utc))
    assert (root / "daily" / "2022-01-01").exists()
    assert not (root / "daily" / "2026-11-30").exists()
    assert not list(root.glob(".partial-*"))
    assert json.loads((root / "last-run.json").read_text())["status"] == "failed"


def test_retention_only_removes_expired_verified_managed_sets(backup_environment):
    repo, root, _ = backup_environment
    manual = root.parent / "backup_20200101_000000_db.tar.gz"
    manual.parent.mkdir(parents=True)
    manual.write_bytes(b"legacy manual archive")
    service.run_backup(repo, root, now=datetime(2022, 1, 1, tzinfo=timezone.utc))
    invalid = root / "daily" / "2020-01-01"
    invalid.mkdir()
    (invalid / "unrecognized.txt").write_text("leave alone")
    service.run_backup(repo, root, now=datetime(2026, 11, 30, tzinfo=timezone.utc))
    assert manual.exists() and invalid.exists()
    for tier, key in service.periods(datetime(2022, 1, 1, tzinfo=timezone.utc)).items():
        assert not (root / tier / key).exists()
    for tier, key in service.periods(datetime(2026, 11, 30, tzinfo=timezone.utc)).items():
        assert (root / tier / key).exists()


def test_calendar_retention_boundaries_and_preview_protect_newest(backup_environment):
    repo, root, _ = backup_environment
    now = datetime(2024, 8, 31, 0, 1, tzinfo=timezone.utc)
    assert service.cutoffs(now, service.DEFAULT_POLICY)["monthly"] == datetime(2024, 2, 29, 0, 1, tzinfo=timezone.utc)
    leap = datetime(2024, 2, 29, 0, 1, tzinfo=timezone.utc)
    assert service.cutoffs(leap, service.DEFAULT_POLICY)["yearly"].date().isoformat() == "2021-02-28"
    first = datetime(2026, 11, 1, 0, 1, tzinfo=timezone.utc)
    service.run_backup(repo, root, now=first)
    assert service.prune(root, repo, service.DEFAULT_POLICY, first + timedelta(days=30), apply=False) == []
    second = datetime(2026, 11, 2, 0, 1, tzinfo=timezone.utc)
    service.run_backup(repo, root, now=second)
    planned = service.prune(root, repo, service.DEFAULT_POLICY, first + timedelta(days=14), apply=False)
    assert str(root / "daily" / "2026-11-01") in planned
    assert (root / "daily" / "2026-11-01").exists()


def test_missing_or_symlink_configuration_stops_before_dump(backup_environment, tmp_path):
    repo, root, calls = backup_environment
    source = repo / "deploy.secrets.env"
    source.unlink()
    with pytest.raises(service.BackupError):
        service.run_backup(repo, root)
    assert not calls
    external = tmp_path / "outside-secret"
    external.write_text("outside")
    source.symlink_to(external)
    with pytest.raises(service.BackupError):
        service.run_backup(repo, root)
    assert not calls


def test_corrupt_existing_period_prevents_promotion_and_pruning(backup_environment):
    repo, root, calls = backup_environment
    first = datetime(2026, 11, 30, 0, 1, tzinfo=timezone.utc)
    service.run_backup(repo, root, now=first)
    # Break only the checksum file by replacing it, preserving other hardlinked tiers.
    weekly = root / "weekly" / "2026-W49" / "SHA256SUMS"
    weekly.unlink(); weekly.write_text("corrupt")
    with pytest.raises(service.BackupError):
        service.run_backup(repo, root, now=first + timedelta(days=1))
    assert (root / "daily" / "2026-11-30").exists()


def test_concurrent_run_rejected_by_lock(backup_environment):
    repo, root, calls = backup_environment
    with service.backup_lock(root):
        with pytest.raises(service.BackupError, match="already running"):
            service.run_backup(repo, root)
    assert not calls


def test_interrupted_dump_cleans_private_staging(backup_environment, monkeypatch):
    repo, root, calls = backup_environment
    def interrupt(*args):
        raise KeyboardInterrupt()
    monkeypatch.setattr(service, "create_postgresql_backup", interrupt)
    with pytest.raises(KeyboardInterrupt):
        service.run_backup(repo, root)
    assert not list(root.glob(".partial-*"))
    assert not list((root / "daily").iterdir())


def test_plan_creates_no_files(backup_environment):
    repo, root, calls = backup_environment
    result = service.run_backup(repo, root, dry_run=True)
    assert result["policy"]["schedule_utc"] == "00:01"
    assert not root.exists() and not calls


def test_cron_update_is_idempotent_and_preserves_unrelated_jobs(tmp_path):
    existing = "MAILTO=operator@example.org\n30 3 * * * /home/eyeimg/backups/prune_backups.sh --apply\n"
    repo = tmp_path / "repo with spaces"
    root = tmp_path / "backups"
    text = scheduler.cron_text(existing, repo, root, "/home/eyeimg/.local/bin/uv")
    assert text.startswith(existing)
    assert text.count("1 0 * * *") == 1
    assert "--no-sync" in text and "--root" in text
    assert scheduler.cron_text(text, repo, root, "/home/eyeimg/.local/bin/uv") == text
    with pytest.raises(service.BackupError):
        scheduler.cron_text(existing + scheduler.BEGIN + "\n", repo, root, "uv")


def test_legacy_bootstrap_is_extended_with_application_without_losing_database(backup_environment):
    repo, root, calls = backup_environment
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    service.run_backup(repo, root, now=now)
    paths = [root / tier / key for tier, key in service.periods(now).items()]
    for path in paths:
        manifest = json.loads((path / "manifest.json").read_text())
        del manifest["artifacts"]["application.tar.gz"]
        (path / "application.tar.gz").unlink()
        (path / "manifest.json").unlink()
        service.atomic_json(path / "manifest.json", manifest)
        (path / "SHA256SUMS").unlink()
        (path / "SHA256SUMS").write_text("".join(f"{service.sha256(path / name)}  {name}\n" for name in sorted((*service.LEGACY_ARTIFACTS, "manifest.json"))))
    inode = (paths[0] / "database.tar.gz").stat().st_ino
    service.run_backup(repo, root, now=now)
    assert len(calls) == 1
    assert (paths[0] / "database.tar.gz").stat().st_ino == inode
    for path in paths:
        service.verify_bundle(path, repo, archives=True)
        assert (path / "application.tar.gz").exists()
