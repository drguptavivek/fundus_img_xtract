#!/usr/bin/env python3
"""Daily PostgreSQL/config backup and retention, run on the host via uv."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from auth.utils import utcnow
from backup_management.service import BackupError, DEFAULT_POLICY, TIERS, backup_lock, policy_for, prune, run_backup, verify_bundle
from backup_management.scheduler import install


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "plan", "retention-preview", "status", "install-cron"))
    parser.add_argument("--root", type=Path, default=Path.home() / "backups" / "scheduled")
    parser.add_argument(
        "--cloud-sync",
        action="store_true",
        help="Require PQC-encrypted (age >= 1.3.1 ML-KEM-768) upload to Default Global cloud storage.",
    )
    args = parser.parse_args(argv)
    print(f"[{utcnow().isoformat()}] Scheduled backup: {args.action}", flush=True)
    try:
        if args.action == "run":
            cloud_flag = True if args.cloud_sync else None
            print(json.dumps(run_backup(REPO, args.root, cloud_sync=cloud_flag), indent=2))
        elif args.action == "plan":
            print(json.dumps(run_backup(REPO, args.root, dry_run=True), indent=2))
        elif args.action == "install-cron":
            print(install(REPO, args.root))
        elif args.action == "retention-preview":
            with backup_lock(args.root):
                policy = policy_for(args.root, REPO)
                print(json.dumps({"would_prune": prune(args.root, REPO, policy, utcnow(), apply=False)}, indent=2))
        else:
            latest = args.root / "last-run.json"
            result = {"last_run": json.loads(latest.read_text()) if latest.exists() else None, "tiers": {}}
            for tier in TIERS:
                parent = args.root / tier
                result["tiers"][tier] = sorted(item.name for item in parent.iterdir() if item.is_dir() and not item.name.startswith('.')) if parent.exists() else []
            print(json.dumps(result, indent=2))
    except KeyboardInterrupt:
        print("Backup interrupted; previous verified sets retained.", file=sys.stderr)
        return 130
    except Exception as error:
        # Environment contents, dump text, and subprocess credentials are never printed.
        message = str(error) if isinstance(error, BackupError) else type(error).__name__
        print(f"BACKUP FAILED: {message}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
