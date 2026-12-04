# Job history archival

The internal Celery maintenance task `archive_old_job_history_task` runs weekly on Sunday at **03:15 UTC**, after the existing host backup cron's nominal **00:01 UTC** time. Backup and archival are independent: there is no backup-success gate or change to the host cron.

Retention is **30 days since the latest job/item activity**. Only terminal parents (`done`, `completed`, `success`, `partial`, `partial_error`, `error`, `failed`, `cancelled`, `canceled`) qualify. Queued/processing parents and processing or unknown child states remain live. A failed historical parent may retain never-started queued children; those are archived exactly as stored, not relabeled successful. Dataset-export-linked jobs stay live to preserve foreign keys, downloads and shared dataset access.

`archived_jobs` stores the original job ID/token, archive timestamp, and complete JSONB snapshots of every job and item column. It deliberately has no cascading references to live clinical/user records. There is no archive UI or new API. Each job is copied and its live job/items removed atomically; an error rolls back both. Locks use `SKIP LOCKED` on parents. Clinical images, grades, reports, inference-run records and files are not moved or deleted.

Each task drains all currently eligible, unlocked history with no per-run job limit. It commits every 200 jobs to keep locks short and logs progress every 2,000 jobs. A fixed 30-day cutoff is used throughout each run. Locked records remain eligible for a later run. Manual runner after the migration is deployed:

```bash
docker compose exec -T celery-general-worker uv run python - --apply < scripts/archive_job_history.py
```

The runner prints committed job/item progress every 2,000 jobs and final totals. It is optional; normal weekly retention does not require it. Moving history reduces active table row counts; PostgreSQL can reuse freed pages, but this operation does not run a blocking `VACUUM FULL` or promise immediate filesystem shrinkage.

Migration `1d2bc6a2f2cb` creates the archive table and index idempotently. Downgrade restores archived jobs/items before dropping the archive table and refuses original-ID collisions instead of overwriting history. Verify migration state with the usual Make targets. General worker and Beat need coordinated restarts to load the new task/schedule; do not restart during active inference work without user approval.
