"""Archive terminal jobs older than 30 days; bounded atomic transactions, no UI."""
import argparse
from dataclasses import asdict
import json

from db_transaction_manager import transaction_scope
from job_history.service import archive_old_jobs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batches", type=int, default=20)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.apply:
        parser.error("Archival moves live job history; pass --apply explicitly after deploying the migration.")
    if not 1 <= args.batches <= 1000:
        parser.error("--batches must be between 1 and 1000")
    for batch in range(args.batches):
        with transaction_scope() as db:
            result = archive_old_jobs(db, limit=200)
        print(json.dumps({"batch": batch + 1, **asdict(result)}), flush=True)
        if result.jobs < 200:
            break


if __name__ == "__main__":
    main()
