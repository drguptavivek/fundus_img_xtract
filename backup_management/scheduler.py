"""Install one user cron entry while preserving all unrelated cron content."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess

from .service import BackupError, policy_for, private_directory

BEGIN = "# BEGIN fundus-img-xtract scheduled backups"
END = "# END fundus-img-xtract scheduled backups"


def cron_text(existing: str, repo: Path, root: Path, uv: str) -> str:
    lines = existing.splitlines()
    if lines.count(BEGIN) != lines.count(END) or lines.count(BEGIN) > 1:
        raise BackupError("Managed cron markers are malformed; refusing to overwrite crontab.")
    if BEGIN in lines:
        start, end = lines.index(BEGIN), lines.index(END)
        if end < start:
            raise BackupError("Managed cron markers are out of order.")
        del lines[start:end + 1]
    command = (
        f"cd {shlex.quote(str(repo.resolve()))} && "
        f"/usr/bin/env UV_CACHE_DIR=/tmp/.uv-cache {shlex.quote(uv)} run --no-sync "
        f"scripts/scheduled_backup.py run --root {shlex.quote(str(root.absolute()))} "
        f">> {shlex.quote(str(root.absolute() / 'backup.log'))} 2>&1"
    ).replace("%", r"\%")
    block = [BEGIN, "# Host timezone verified UTC; daily at 00:01 UTC.", "1 0 * * * " + command, END]
    return "\n".join(lines + block) + "\n"


def install(repo: Path, root: Path) -> str:
    # Debian cron follows the host timezone, not a portable CRON_TZ override.
    zone = str(Path("/etc/localtime").resolve())
    if zone.rsplit("/", 1)[-1] not in {"UTC", "UCT", "GMT", "Universal", "Zulu"}:
        raise BackupError("Host timezone is not UTC; refusing to install a misleading 00:01 UTC cron schedule.")
    uv = shutil.which("uv")
    if uv is None:
        raise BackupError("uv was not found on PATH.")
    private_directory(root)
    policy_for(root, repo)
    logfile = root / "backup.log"
    descriptor = os.open(logfile, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.fchmod(descriptor, 0o600)
    os.close(descriptor)
    current = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if current.returncode and not (current.returncode == 1 and "no crontab for" in current.stderr.lower()):
        raise BackupError("Could not read current crontab; it was not modified.")
    text = cron_text(current.stdout if current.returncode == 0 else "", repo, root, uv)
    subprocess.run(["crontab", "-"], input=text, text=True, check=True)
    confirmed = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=True)
    if confirmed.stdout != text:
        raise BackupError("Installed crontab did not match the prepared schedule; inspect crontab -l.")
    return text
