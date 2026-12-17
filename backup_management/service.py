"""Atomic local backup sets, tier promotion, and narrowly scoped retention."""
from __future__ import annotations

import calendar
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from auth.utils import utcnow
from scripts.backup_db import create_app_backup, create_postgresql_backup, report_progress

CONFIG_FILES = (
    "deploy.config.env", "deploy.secrets.env", "develop.config.env",
    "docker-compose.yml", "docker-compose.override.yml", "docker-compose.stats.yml", "pyproject.toml",
)
TIERS = ("daily", "weekly", "monthly", "yearly")
PERIOD_PATTERNS = {"daily": r"\d{4}-\d{2}-\d{2}", "weekly": r"\d{4}-W\d{2}", "monthly": r"\d{4}-\d{2}", "yearly": r"\d{4}"}
LEGACY_ARTIFACTS = ("database.tar.gz", "configuration.tar.gz")
ARTIFACTS = (*LEGACY_ARTIFACTS, "application.tar.gz")
MEMBERS = frozenset((*ARTIFACTS, "manifest.json", "SHA256SUMS"))
DEFAULT_POLICY = {"version": 1, "daily_days": 14, "weekly_months": 6, "monthly_months": 6, "yearly_years": 3, "schedule_utc": "00:01"}


class BackupError(RuntimeError):
    pass


def private_directory(path: Path) -> None:
    if path.is_symlink():
        raise BackupError(f"Refusing symbolic-link directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


@contextmanager
def backup_lock(root: Path):
    private_directory(root)
    path = root / ".backup.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("Another scheduled backup is already running.") from None
        yield
    finally:
        os.close(descriptor)


def atomic_json(path: Path, value: dict) -> None:
    temporary = path.with_name("." + path.name + "." + uuid4().hex)
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            temporary.chmod(0o600)
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def policy_for(root: Path, repo: Path) -> dict:
    path = root / "policy.json"
    expected = {**DEFAULT_POLICY, "project_root": str(repo.resolve()), "configuration_files": list(CONFIG_FILES), "artifacts": list(ARTIFACTS)}
    if path.exists():
        if path.is_symlink():
            raise BackupError("Refusing symbolic-link policy file.")
        policy = json.loads(path.read_text())
        if policy == {key: value for key, value in expected.items() if key != "artifacts"}:
            atomic_json(path, expected)
            return expected
        if policy != expected:
            raise BackupError("Backup policy differs from the approved policy; review policy.json before proceeding.")
        return policy
    atomic_json(path, expected)
    return expected


def periods(now: datetime) -> dict[str, str]:
    now = now.astimezone(timezone.utc)
    iso_year, iso_week, _ = now.isocalendar()
    return {"daily": now.strftime("%Y-%m-%d"), "weekly": f"{iso_year}-W{iso_week:02d}", "monthly": now.strftime("%Y-%m"), "yearly": now.strftime("%Y")}


def months_before(now: datetime, months: int) -> datetime:
    serial = now.year * 12 + now.month - 1 - months
    year, month = divmod(serial, 12)
    month += 1
    return now.replace(year=year, month=month, day=min(now.day, calendar.monthrange(year, month)[1]))


def cutoffs(now: datetime, policy: dict) -> dict[str, datetime]:
    return {"daily": now - timedelta(days=policy["daily_days"]), "weekly": months_before(now, policy["weekly_months"]), "monthly": months_before(now, policy["monthly_months"]), "yearly": months_before(now, 12 * policy["yearly_years"])}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def configuration_archive(repo: Path, destination: Path) -> None:
    with report_progress("Configuration archive", destination):
        with tarfile.open(destination, "w:gz") as archive:
            destination.chmod(0o600)
            for name in CONFIG_FILES:
                source = repo / name
                descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(descriptor, "rb") as stream:
                    before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(before.st_mode):
                        raise BackupError(f"Configuration is not a regular file: {name}")
                    info = tarfile.TarInfo(name)
                    info.size = before.st_size
                    info.mode = 0o600
                    info.mtime = before.st_mtime
                    archive.addfile(info, stream)
                    after = os.fstat(stream.fileno())
                    if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                        raise BackupError(f"Configuration changed while reading: {name}; retry the backup.")
    with tarfile.open(destination, "r:gz") as archive:
        if archive.getnames() != list(CONFIG_FILES) or any(not item.isfile() for item in archive.getmembers()):
            raise BackupError("Configuration archive members did not match the approved inventory.")
        for item in archive:
            stream = archive.extractfile(item)
            while stream.read(1024 * 1024):
                pass


def verify_bundle(path: Path, repo: Path, *, archives: bool = False, digest_cache: dict | None = None) -> dict:
    if path.is_symlink() or not path.is_dir() or {item.name for item in path.iterdir()} not in (MEMBERS, frozenset((*LEGACY_ARTIFACTS, "manifest.json", "SHA256SUMS"))):
        raise BackupError(f"Unrecognized backup set: {path}")
    for item in path.iterdir():
        name = item.name
        if item.is_symlink() or not item.is_file():
            raise BackupError(f"Unsafe backup member: {item.name}")
    manifest = json.loads((path / "manifest.json").read_text())
    if manifest.get("version") != 1 or manifest.get("project_root") != str(repo.resolve()) or manifest.get("configuration_files") != list(CONFIG_FILES):
        raise BackupError(f"Backup manifest does not match this project: {path}")
    created = datetime.fromisoformat(manifest["created_at"])
    if created.tzinfo is None:
        raise BackupError("Backup timestamp must include UTC timezone.")
    artifact_names = tuple(manifest.get("artifacts", {}))
    if set(artifact_names) not in (set(ARTIFACTS), set(LEGACY_ARTIFACTS)):
        raise BackupError("Backup manifest has unexpected artifacts.")
    actual_digests = {}
    for name in (*artifact_names, "manifest.json"):
        item = path / name
        info = item.stat()
        key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        digest = digest_cache.get(key) if digest_cache is not None else None
        if digest is None:
            digest = sha256(item)
            if digest_cache is not None:
                digest_cache[key] = digest
        actual_digests[name] = digest
        if name in artifact_names and manifest["artifacts"][name] != {"sha256": digest, "bytes": info.st_size}:
            raise BackupError(f"Backup checksum or size mismatch: {path / name}")
    expected_checksums = "".join(f"{actual_digests[name]}  {name}\n" for name in sorted(actual_digests))
    if (path / "SHA256SUMS").read_text() != expected_checksums:
        raise BackupError(f"Checksum manifest mismatch: {path}")
    if archives:
        for name in artifact_names:
            with tarfile.open(path / name, "r:gz") as archive:
                members = archive.getmembers()
                if name == "configuration.tar.gz" and [m.name for m in members] != list(CONFIG_FILES):
                    raise BackupError("Configuration archive inventory mismatch.")
                if name == "database.tar.gz" and (len(members) != 1 or not members[0].name.endswith("_db.sql")):
                    raise BackupError("Database archive does not contain one SQL dump.")
                for member in members:
                    if name != "application.tar.gz" and not member.isfile():
                        raise BackupError("Data/config archives may contain only regular files.")
                    if member.isfile():
                        stream = archive.extractfile(member)
                        while stream.read(1024 * 1024):
                            pass
    return manifest


def _write_manifest(path: Path, repo: Path, created_at: str, **extra) -> None:
    manifest = {"version": 1, "created_at": created_at, "project_root": str(repo), "configuration_files": list(CONFIG_FILES), "artifacts": {name: {"sha256": sha256(path / name), "bytes": (path / name).stat().st_size} for name in ARTIFACTS}, **extra}
    atomic_json(path / "manifest.json", manifest)
    (path / "SHA256SUMS").write_text("".join(f"{sha256(path / name)}  {name}\n" for name in sorted((*ARTIFACTS, "manifest.json"))))
    (path / "SHA256SUMS").chmod(0o600)


def _add_application(path: Path, repo: Path) -> None:
    manifest = verify_bundle(path, repo, archives=True)
    if "application.tar.gz" in manifest["artifacts"]:
        return
    temporary = path.parent / (".partial-" + uuid4().hex)
    previous = path.parent / (".previous-" + uuid4().hex)
    private_directory(temporary)
    try:
        for name in LEGACY_ARTIFACTS:
            os.link(path / name, temporary / name)
        app = create_app_backup(temporary, utcnow().strftime("%Y%m%d_%H%M%S"), include_env=False, source_only=True)
        if app is None:
            raise BackupError("Application archive failed; existing bootstrap set retained.")
        os.replace(app, temporary / "application.tar.gz")
        (temporary / "application.tar.gz").chmod(0o600)
        _write_manifest(temporary, repo, manifest["created_at"], application_added_at=utcnow().isoformat())
        verify_bundle(temporary, repo, archives=True)
        os.rename(path, previous)
        try:
            os.rename(temporary, path)
        except BaseException:
            os.rename(previous, path)
            raise
        shutil.rmtree(previous)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def _promote(source: Path, destination: Path, repo: Path) -> bool:
    if destination.exists() or destination.is_symlink():
        existing = verify_bundle(destination, repo)
        source_manifest = verify_bundle(source, repo)
        if "application.tar.gz" not in existing["artifacts"] and existing["created_at"] == source_manifest["created_at"]:
            temporary = destination.parent / (".partial-" + uuid4().hex)
            previous = destination.parent / (".previous-" + uuid4().hex)
            private_directory(temporary)
            try:
                for name in MEMBERS:
                    os.link(source / name, temporary / name)
                verify_bundle(temporary, repo)
                os.rename(destination, previous)
                try:
                    os.rename(temporary, destination)
                except BaseException:
                    os.rename(previous, destination)
                    raise
                shutil.rmtree(previous)
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)
            return True
        return False
    temporary = destination.parent / (".partial-" + uuid4().hex)
    private_directory(temporary)
    try:
        for name in MEMBERS:
            os.link(source / name, temporary / name)
        verify_bundle(temporary, repo)
        os.rename(temporary, destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return True


def prune(root: Path, repo: Path, policy: dict, now: datetime, *, apply: bool = False) -> list[str]:
    removed = []
    cache = {}
    for tier in TIERS:
        parent = root / tier
        if parent.is_symlink():
            raise BackupError(f"Refusing symbolic-link tier: {parent}")
        if not parent.exists():
            continue
        verified = []
        for path in sorted(parent.iterdir()):
            if not re.fullmatch(PERIOD_PATTERNS[tier], path.name):
                continue
            try:
                manifest = verify_bundle(path, repo, digest_cache=cache)
                created = datetime.fromisoformat(manifest["created_at"])
                verified.append((created, path))
            except (BackupError, ValueError, OSError, KeyError) as error:
                print(f"RETAIN unverified set: {path} ({type(error).__name__})", flush=True)
        newest = max((created for created, _ in verified), default=None)
        cutoff = cutoffs(now, policy)[tier]
        for created, path in verified:
            if created <= cutoff and created != newest:
                print(f"{'PRUNE' if apply else 'WOULD PRUNE'} {path}", flush=True)
                removed.append(str(path))
                if apply:
                    for member in path.iterdir():
                        member.unlink()
                    path.rmdir()
    return removed


def _sync_scheduled_bundles_to_cloud(
    root: Path,
    selected_periods: dict[str, str],
    tiers_to_sync: list[str],
    *,
    require_cloud: bool,
) -> dict:
    """Encrypt and upload verified scheduled bundles to Default Global cloud storage."""
    from db_transaction_manager import get_db_session
    from object_storage.backup_sync import cloud_backup_sync_enabled, upload_scheduled_backup_set
    from object_storage.exceptions import ObjectStorageError

    if not require_cloud and not cloud_backup_sync_enabled():
        return {"status": "disabled", "uploaded_keys": []}

    uploaded_keys: list[str] = []
    s3_config_id = None
    bucket = None
    try:
        with get_db_session() as db:
            for tier in tiers_to_sync:
                period = selected_periods[tier]
                bundle_dir = root / tier / period
                batch = upload_scheduled_backup_set(
                    db,
                    bundle_dir,
                    tier=tier,
                    period=period,
                    require_cloud=True,
                )
                s3_config_id = batch.s3_config_id
                bucket = batch.bucket
                uploaded_keys.extend(item.full_key for item in batch.uploaded)
    except ObjectStorageError as exc:
        raise BackupError(f"PQC cloud backup sync failed: {exc}") from exc

    return {
        "status": "uploaded",
        "s3_config_id": s3_config_id,
        "bucket": bucket,
        "tiers": list(tiers_to_sync),
        "uploaded_keys": uploaded_keys,
    }


def run_backup(
    repo: Path,
    root: Path,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    cloud_sync: bool | None = None,
) -> dict:
    repo, root = repo.resolve(), root.absolute()
    now = (now or utcnow()).astimezone(timezone.utc)
    if dry_run:
        return {"backup_root": str(root), "periods": periods(now), "policy": DEFAULT_POLICY, "configuration_files": list(CONFIG_FILES), "artifacts": list(ARTIFACTS)}
    previous_umask = os.umask(0o077)
    try:
        with backup_lock(root):
            policy = policy_for(root, repo)
            for tier in TIERS:
                private_directory(root / tier)
            selected_periods = periods(now)
            destination = root / "daily" / selected_periods["daily"]
            staging = root / (".partial-" + uuid4().hex)
            try:
                if destination.exists() or destination.is_symlink():
                    _add_application(destination, repo)
                    print(f"Reusing verified daily set: {destination}", flush=True)
                else:
                    # Fail before dumping when any required restore configuration is absent.
                    for name in CONFIG_FILES:
                        source = repo / name
                        if source.is_symlink() or not source.is_file():
                            raise BackupError(f"Missing or unsafe required configuration: {name}")
                    private_directory(staging)
                    configuration_archive(repo, staging / "configuration.tar.gz")
                    original = create_postgresql_backup(staging, now.strftime("%Y%m%d_%H%M%S"))
                    if original is None:
                        raise BackupError("Database dump/archive failed; retention was not run.")
                    os.replace(original, staging / "database.tar.gz")
                    (staging / "database.tar.gz").chmod(0o600)
                    app = create_app_backup(staging, now.strftime("%Y%m%d_%H%M%S"), include_env=False, source_only=True)
                    if app is None:
                        raise BackupError("Application archive failed; retention was not run.")
                    os.replace(app, staging / "application.tar.gz")
                    (staging / "application.tar.gz").chmod(0o600)
                    _write_manifest(staging, repo, now.isoformat())
                    verify_bundle(staging, repo, archives=True)
                    os.rename(staging, destination)
                    print(f"Verified backup committed: {destination}", flush=True)
                promoted_tiers: list[str] = ["daily"]
                for tier in TIERS[1:]:
                    if _promote(destination, root / tier / selected_periods[tier], repo):
                        promoted_tiers.append(tier)
                removed = prune(root, repo, policy, now, apply=True)
                cloud_result = (
                    {"status": "disabled", "uploaded_keys": []}
                    if cloud_sync is False
                    else _sync_scheduled_bundles_to_cloud(
                        root,
                        selected_periods,
                        promoted_tiers,
                        require_cloud=bool(cloud_sync),
                    )
                )
                result = {
                    "status": "success",
                    "completed_at": utcnow().isoformat(),
                    "snapshot_at": now.isoformat(),
                    "daily_set": str(destination),
                    "periods": selected_periods,
                    "pruned_sets": removed,
                    "cloud_sync": cloud_result,
                }
                atomic_json(root / "last-run.json", result)
                return result
            except BaseException as error:
                if staging.exists():
                    shutil.rmtree(staging)
                atomic_json(root / "last-run.json", {"status": "failed", "attempted_at": now.isoformat(), "error_type": type(error).__name__})
                raise
    finally:
        os.umask(previous_umask)
