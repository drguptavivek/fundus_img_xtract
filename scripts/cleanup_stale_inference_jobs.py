"""Scan stale jobs; explicitly close one abandoned DR/DME batch with --apply.

Run inside the general worker container. Defaults to a READ ONLY rolled-back scan.
Never changes inference runs or grades, including runs shared with newer jobs.
"""
import argparse
import json
import socket

from sqlalchemy import text
from celery_app import celery_app
from db_transaction_manager import transaction_scope
from remote_inference.batch_recovery import cleanup_abandoned_batches, worker_snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and not args.token:
        parser.error("--apply requires one explicit --token")
    snapshot = worker_snapshot(celery_app, required_node=f"celery@{socket.gethostname()}")
    with transaction_scope() as db:
        if not args.apply:
            db.execute(text("SET TRANSACTION READ ONLY"))
        db.execute(text("SET LOCAL statement_timeout = '20s'"))
        rows = cleanup_abandoned_batches(db, snapshot, token=args.token, apply=args.apply)
        for row in rows:
            print(json.dumps(row, default=str))
        print(json.dumps({"mode": "apply" if args.apply else "dry_run", "stale_jobs": len(rows),
                          "closed_jobs": sum("closed_items" in row for row in rows)}))
        if not args.apply:
            db.rollback()


if __name__ == "__main__":
    main()
