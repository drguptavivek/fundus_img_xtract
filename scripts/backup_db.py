#!/usr/bin/env python3
"""
Script to create timestamped database and app backups on the host.

USAGE:
    uv run scripts/backup_db.py
    uv run scripts/backup_db.py --db-only

DESCRIPTION:
This script creates a complete backup of the PostgreSQL database by:
1. Running pg_dump inside the Docker Compose db service
2. Writing the dump to ~/backups on the host
3. Verifying gzip integrity and md5 checksums for the produced archives

By default it also backs up app code. --db-only skips the app archive.

Backup files:
- backup_YYYYMMDD_HHMMSS_db.tar.gz
- backup_YYYYMMDD_HHMMSS_app.tar.gz
- backup_YYYYMMDD_HHMMSS_checksums.md5
"""

import argparse
import hashlib
import os
import subprocess
import tarfile
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath


APP_BACKUP_EXCLUDED_ROOTS = frozenset(
    {
        ".git",
        ".venv",
        "REMIDIO_Samples",
        "backups",
        "files",
        "logs",
        "tmp",
        "scratchpad",
        ".aws",
        ".ssh",
        ".codex",
        ".agents",
    }
)
APP_BACKUP_EXCLUDED_DIR_NAMES = frozenset({
    "__pycache__", ".git", ".venv", "venv", "node_modules", ".dart_tool",
    "build", "dist", ".gradle", ".pub-cache", ".pytest_cache", ".mypy_cache", ".ruff_cache",
})
PROGRESS_INTERVAL_SECONDS = 15
APP_SOURCE_EXCLUDED_ROOT_SUFFIXES = frozenset({
    ".sql", ".csv", ".xls", ".xlsx", ".parquet", ".arrow", ".duckdb", ".sqlite", ".sqlite3", ".db",
    ".zip", ".gz", ".tgz", ".7z", ".rar", ".bak", ".onnx", ".pt", ".pth", ".h5", ".hdf5", ".tflite",
})


def format_file_size(size_bytes):
    """Return a compact, human-readable file size."""
    size = float(size_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


@contextmanager
def report_progress(label, output_path=None, interval=PROGRESS_INTERVAL_SECONDS):
    """Print periodic progress while a long-running backup phase is active."""
    stopped = threading.Event()
    started_at = time.monotonic()

    def reporter():
        while not stopped.wait(interval):
            elapsed = int(time.monotonic() - started_at)
            size_note = ""
            if output_path is not None:
                try:
                    size_note = f", output {format_file_size(output_path.stat().st_size)}"
                except FileNotFoundError:
                    size_note = ", output pending"
            print(f"  {label}: still running ({elapsed}s{size_note})", flush=True)

    thread = threading.Thread(target=reporter, name="backup-progress", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join()


def compute_md5(file_path):
    """Compute md5 hash for a file."""
    md5 = hashlib.md5()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            md5.update(chunk)
    return md5.hexdigest()

def verify_md5(file_path, expected_digest):
    """Verify md5 hash matches expected value."""
    actual = compute_md5(file_path)
    if actual != expected_digest:
        raise ValueError(f"MD5 mismatch for {file_path.name}")
    print(f"MD5 OK: {file_path.name} {actual}")

def verify_gzip(file_path):
    """Verify gzip integrity for a .gz file."""
    print(f"GZIP CHECK: {file_path.name}")
    subprocess.run(["gzip", "-t", str(file_path)], check=True)
    print(f"GZIP OK: {file_path.name}")

def is_app_backup_excluded(member_name, repo_name):
    """Return True when a tar member should be omitted from app backups."""
    parts = PurePosixPath(member_name).parts
    if parts and parts[0] == repo_name:
        parts = parts[1:]
    if not parts:
        return False
    if parts[0] in APP_BACKUP_EXCLUDED_ROOTS:
        return True
    if parts[0] == ".beads" and len(parts) > 1 and parts[1] not in {"config.yaml", "metadata.json", "issues.jsonl"}:
        return True
    return any(part in APP_BACKUP_EXCLUDED_DIR_NAMES for part in parts)

def create_postgresql_backup(backup_dir, timestamp):
    """Create tar.gz backup for PostgreSQL database."""
    sql_filename = f"backup_{timestamp}_db.sql"
    tar_filename = f"backup_{timestamp}_db.tar.gz"
    
    sql_path = backup_dir / sql_filename
    tar_path = backup_dir / tar_filename
    
    try:
        print("Creating SQL dump using Docker Compose db service...")
        with open(sql_path, 'w') as f:
            with report_progress("SQL dump", sql_path):
                subprocess.run([
                    "docker", "compose", "exec", "-T", "db",
                    "bash", "-lc",
                    'pg_dump -U "$POSTGRES_APP_USER" -d "$POSTGRES_APP_DB"'
                ], stdout=f, check=True)
        
        print(f"SQL dump created: {sql_filename}")
        print(f"Creating compressed archive: {tar_filename}...")
        with report_progress("Database archive", tar_path):
            with tarfile.open(tar_path, "w:gz") as tar:
                tar.add(sql_path, arcname=sql_filename)
        os.remove(sql_path)
        verify_gzip(tar_path)
        
        print(f"Backup completed successfully: {tar_filename}")
        return tar_path
        
    except KeyboardInterrupt:
        print("\nBackup interrupted; removing partial database files.")
        if sql_path.exists():
            os.remove(sql_path)
        if tar_path.exists():
            os.remove(tar_path)
        raise
    except subprocess.CalledProcessError as e:
        print(f"Error creating PostgreSQL dump: {e}")
        if sql_path.exists():
            os.remove(sql_path)
        if tar_path.exists():
            os.remove(tar_path)
        return None
    except Exception as e:
        print(f"Error during backup: {e}")
        if sql_path.exists():
            os.remove(sql_path)
        if tar_path.exists():
            os.remove(tar_path)
        return None

def create_app_backup(backup_dir, timestamp, *, include_env=True, source_only=False):
    """Create tar.gz backup of app code while excluding local runtime data."""
    tar_filename = f"backup_{timestamp}_app.tar.gz"
    tar_path = backup_dir / tar_filename

    repo_root = Path(__file__).resolve().parents[1]
    repo_name = repo_root.name

    def tar_filter(tarinfo):
        if is_app_backup_excluded(tarinfo.name, repo_name):
            return None
        if not include_env and PurePosixPath(tarinfo.name).name.endswith(".env"):
            return None
        if source_only:
            member = PurePosixPath(tarinfo.name)
            if len(member.parts) == 2 and member.suffix.lower() in APP_SOURCE_EXCLUDED_ROOT_SUFFIXES:
                return None
        return tarinfo

    try:
        print(f"Creating app backup archive: {tar_filename}...")
        with report_progress("App archive", tar_path):
            with tarfile.open(tar_path, "w:gz") as tar:
                tar.add(repo_root, arcname=repo_root.name, filter=tar_filter)
        verify_gzip(tar_path)
        print(f"App backup completed successfully: {tar_filename}")
        return tar_path
    except KeyboardInterrupt:
        print("\nBackup interrupted; removing partial app archive.")
        if tar_path.exists():
            os.remove(tar_path)
        raise
    except Exception as e:
        print(f"Error during app backup: {e}")
        if tar_path.exists():
            os.remove(tar_path)
        return None

def main(argv=None):
    """Main backup function."""
    parser = argparse.ArgumentParser(description="Back up PostgreSQL and optionally app code to ~/backups.")
    parser.add_argument("--db-only", action="store_true", help="Back up only PostgreSQL; skip the app code archive.")
    parser.add_argument(
        "--cloud-sync",
        action="store_true",
        help="Encrypt copies with PQC age (>= 1.3.1 ML-KEM-768) and upload to Default Global cloud storage.",
    )
    args = parser.parse_args(argv)
    print("=" * 60)
    print("Database Backup Script")
    print("=" * 60)
    
    # Ensure backups directory exists in home
    backup_dir = Path.home() / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    print(f"\nBackup directory: {backup_dir}")
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_file = create_postgresql_backup(backup_dir, timestamp)
    app_backup_file = None if args.db_only else create_app_backup(backup_dir, timestamp)
    complete = bool(backup_file and (args.db_only or app_backup_file))
    checksums_path = backup_dir / f"backup_{timestamp}_checksums.md5"
    checksums = {}
    if backup_file:
        checksums[backup_file.name] = compute_md5(backup_file)
    if app_backup_file:
        checksums[app_backup_file.name] = compute_md5(app_backup_file)
    if checksums and complete:
        for name, digest in checksums.items():
            file_path = backup_dir / name
            print(f"MD5: {name} {digest}")
            verify_md5(file_path, digest)
        with open(checksums_path, "w") as f:
            for name, digest in sorted(checksums.items()):
                f.write(f"{digest}  {name}\n")
    
    if complete:
        # Get file size for reporting
        file_size = backup_file.stat().st_size
        file_size_mb = file_size / (1024 * 1024)
        
        print("=" * 60)
        print(f"SUCCESS: Backup created!")
        print(f"File: {backup_file.name}")
        print(f"Size: {file_size_mb:.2f} MB")
        print(f"Location: {backup_file}")
        if app_backup_file:
            app_file_size = app_backup_file.stat().st_size
            app_file_size_mb = app_file_size / (1024 * 1024)
            print(f"App File: {app_backup_file.name}")
            print(f"App Size: {app_file_size_mb:.2f} MB")
            print(f"App Location: {app_backup_file}")
        if checksums:
            print(f"Checksums: {checksums_path}")
        repo_root = Path(__file__).resolve().parents[1]
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        from object_storage.backup_sync import cloud_backup_sync_enabled, upload_manual_backup_files

        if args.cloud_sync or cloud_backup_sync_enabled():
            from db_transaction_manager import get_db_session

            upload_paths = [backup_file]
            if app_backup_file:
                upload_paths.append(app_backup_file)
            if checksums_path.exists():
                upload_paths.append(checksums_path)
            with get_db_session() as db:
                batch = upload_manual_backup_files(
                    db,
                    upload_paths,
                    timestamp=timestamp,
                    require_cloud=True,
                )
            print(f"Cloud PQC Sync: uploaded {len(batch.uploaded)} .age object(s) to bucket '{batch.bucket}'")
            for item in batch.uploaded:
                print(f"  - {item.full_key} ({item.ciphertext_bytes} bytes)")
        print("=" * 60)
    else:
        print("=" * 60)
        print("ERROR: Backup failed!")
        print("=" * 60)
        sys.exit(1)

if __name__ == "__main__":
    main()
