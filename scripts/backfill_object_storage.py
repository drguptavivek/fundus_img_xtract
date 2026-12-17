#!/usr/bin/env python3
"""Resumable facility cloud object storage backfill across all 8 media/report models.

Usage (inside web container via Compose):
    # Dry-run sizing estimate (counts, GiB, missing local files — makes zero writes)
    make script SCRIPT=scripts/backfill_object_storage.py ARGS="--dry-run"

    # Enqueue up to 5000 unsynced objects onto the Celery s3_sync queue
    make script SCRIPT=scripts/backfill_object_storage.py ARGS="--apply --max-items 5000"

    # Execute directly in-process with rate limiting (items/sec) instead of Celery
    make script SCRIPT=scripts/backfill_object_storage.py ARGS="--apply --inline --rate-limit 10"
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from db_transaction_manager import get_db_session, transaction_scope
from models import S3SyncStatus
from object_storage.resolver import get_default_global_config
from object_storage.sync_service import (
    FILE_TYPE_TO_MODEL,
    execute_sync_upload,
    scan_or_enqueue_backfill,
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Inspect unsynced local objects & GiB sizing without writes.")
    mode.add_argument("--apply", action="store_true", help="Enqueue unsynced objects for cloud mirroring (INV-1 EXIF strip enforced in worker).")
    parser.add_argument(
        "--model",
        dest="models",
        action="append",
        choices=sorted(FILE_TYPE_TO_MODEL.keys()),
        help="Restrict to one or more file_type values (repeatable).",
    )
    parser.add_argument("--project-id", type=int, default=None, help="Restrict backfill to one project ID.")
    parser.add_argument("--batch-size", type=int, default=500, help="DB query batch size (default: 500).")
    parser.add_argument("--max-items", type=int, default=None, help="Maximum variant objects to enqueue in this run.")
    parser.add_argument("--inline", action="store_true", help="Upload immediately in-process instead of dispatching to Celery.")
    parser.add_argument("--rate-limit", type=float, default=0.0, help="Optional max uploads/sec when using --inline (0 = unlimited).")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary.")
    args = parser.parse_args(argv)

    file_types = tuple(args.models) if args.models else None

    if args.dry_run:
        with get_db_session() as db:
            default_cfg = get_default_global_config(db)
            stats = scan_or_enqueue_backfill(
                db,
                file_types=file_types,
                project_id=args.project_id,
                batch_size=args.batch_size,
                apply=False,
            )
            default_info = (
                {"id": default_cfg.id, "name": default_cfg.name, "bucket": default_cfg.bucket_name}
                if default_cfg is not None
                else None
            )
    else:
        with transaction_scope() as db:
            default_cfg = get_default_global_config(db)
            stats = scan_or_enqueue_backfill(
                db,
                file_types=file_types,
                project_id=args.project_id,
                batch_size=args.batch_size,
                max_items=args.max_items,
                apply=True,
                dispatch_after_commit=(not args.inline),
            )
            default_info = (
                {"id": default_cfg.id, "name": default_cfg.name, "bucket": default_cfg.bucket_name}
                if default_cfg is not None
                else None
            )

        if args.inline:
            interval = (1.0 / args.rate_limit) if args.rate_limit and args.rate_limit > 0 else 0.0
            with get_db_session() as db:
                pending_ids = [
                    row.id
                    for row in db.query(S3SyncStatus)
                    .filter(S3SyncStatus.operation == "upload", S3SyncStatus.status == "pending")
                    .order_by(S3SyncStatus.id.asc())
                    .limit(args.max_items or 100000)
                    .all()
                ]
            synced = 0
            failed = 0
            for sid in pending_ids:
                t0 = time.monotonic()
                with transaction_scope() as db:
                    res = execute_sync_upload(db, sid)
                if res.get("status") == "success":
                    synced += 1
                elif res.get("status") == "failed":
                    failed += 1
                if interval > 0:
                    elapsed = time.monotonic() - t0
                    if elapsed < interval:
                        time.sleep(interval - elapsed)
            if not args.json:
                print(f"Inline execution finished: synced={synced}, failed={failed}")

    total_files = sum(s.existing_files for s in stats)
    total_bytes = sum(s.total_bytes for s in stats)
    total_enqueued = sum(s.enqueued_items for s in stats)

    payload = {
        "mode": "dry_run" if args.dry_run else ("apply_inline" if args.inline else "apply_celery"),
        "default_global_config": default_info,
        "totals": {
            "candidate_rows": sum(s.candidate_rows for s in stats),
            "existing_files": total_files,
            "missing_files": sum(s.missing_files for s in stats),
            "total_bytes": total_bytes,
            "total_gib": round(total_bytes / (1024**3), 4),
            "enqueued_items": total_enqueued,
        },
        "by_type": [
            {
                "file_type": s.file_type,
                "candidate_rows": s.candidate_rows,
                "existing_files": s.existing_files,
                "missing_files": s.missing_files,
                "total_gib": round(s.total_bytes / (1024**3), 4),
                "enqueued_items": s.enqueued_items,
            }
            for s in stats
        ],
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Mode: {payload['mode']}")
        print(f"Default Global Storage: {default_info or 'NONE CONFIGURED'}")
        print(f"{'Model':<26} {'Rows':>8} {'Files':>8} {'Missing':>8} {'GiB':>10} {'Enqueued':>10}")
        print("-" * 76)
        for row in payload["by_type"]:
            print(
                f"{row['file_type']:<26} {row['candidate_rows']:>8} {row['existing_files']:>8} "
                f"{row['missing_files']:>8} {row['total_gib']:>10.4f} {row['enqueued_items']:>10}"
            )
        print("-" * 76)
        t = payload["totals"]
        print(
            f"{'TOTAL':<26} {t['candidate_rows']:>8} {t['existing_files']:>8} "
            f"{t['missing_files']:>8} {t['total_gib']:>10.4f} {t['enqueued_items']:>10}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
