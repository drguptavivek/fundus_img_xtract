"""Archive terminal jobs older than 30 days; bounded atomic transactions, no UI."""
import argparse
from dataclasses import asdict
import json

from job_history.service import drain_old_jobs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.apply:
        parser.error("Archival moves live job history; pass --apply explicitly after deploying the migration.")
    def progress(total):
        if total.jobs % 2000 == 0:
            print(json.dumps({"progress": asdict(total)}), flush=True)
    total = drain_old_jobs(progress=progress)
    print(json.dumps({"complete": asdict(total)}), flush=True)


if __name__ == "__main__":
    main()
