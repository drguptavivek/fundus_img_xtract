# Host backup commands

Run from the repository root on the host, where Docker Compose can access the production `db` service:

```bash
make backup      # PostgreSQL database and app code
make backup-db   # PostgreSQL database only
```

Both commands use `uv run scripts/backup_db.py`. Database-only mode passes `--db-only`; it skips app-code archiving and succeeds once the database archive and checksum verification complete.

Artifacts are written to `~/backups/`:

- `backup_YYYYMMDD_HHMMSS_db.tar.gz`: PostgreSQL SQL dump, compressed in a tar archive.
- `backup_YYYYMMDD_HHMMSS_checksums.md5`: checksum manifest for the archives produced by that run.
- `backup_YYYYMMDD_HHMMSS_app.tar.gz`: app code, produced only by `make backup`.

The existing database dump, gzip integrity check, MD5 verification, progress heartbeats, and partial-file cleanup on interruption are shared by both modes. A failed database-only backup exits with a nonzero status. No service restart is required.

Inspect command-line options without running a backup:

```bash
uv run scripts/backup_db.py --help
```

## Scheduled database and configuration backups

The managed schedule runs on the **host at 00:01 UTC every day** using the `eyeimg` user's crontab. It is independent of Flask and Celery and requires no application-service restart. The installer verifies that the host timezone is UTC before creating the cron entry, and preserves unrelated cron entries.

Each successful daily snapshot contains:

- `database.tar.gz`: the PostgreSQL SQL dump, using the same dump/archive tooling as manual backups.
- `application.tar.gz`: application source, templates, static branding/icons and dependency manifests; excludes runtime data and heavy build/history folders.
- `configuration.tar.gz`: exactly `deploy.config.env`, `deploy.secrets.env`, `develop.config.env`, `docker-compose.yml`, `docker-compose.override.yml`, `docker-compose.stats.yml`, and `pyproject.toml`.
- `manifest.json` and `SHA256SUMS`: source identity, UTC timestamp, approved configuration inventory, sizes and SHA-256 checksums.

Configuration values are never written to console/logs. Managed directories have mode `0700`; archives/manifests have mode `0600`, and configuration members restore with mode `0600`. Do not publish or commit these archives.

Location: `~/backups/scheduled/` (on this server, `/home/eyeimg/backups/scheduled/`).

| Tier | Snapshot selection | Retention |
|---|---|---|
| `daily/YYYY-MM-DD/` | First successful snapshot of each UTC day | 14 days |
| `weekly/YYYY-Www/` | First successful snapshot of each ISO week | 6 calendar months |
| `monthly/YYYY-MM/` | First successful snapshot of each calendar month | 6 calendar months |
| `yearly/YYYY/` | First successful snapshot of each calendar year | 3 calendar years |

One database dump, source archive and configuration archive per day are promoted to the needed tiers with hardlinks. No additional dump or secret-copy process is needed on weekly/monthly/yearly dates. The first successful run bootstraps the current week/month/year; if a boundary run was missed, the next successful daily run creates the missing period. Repeating the command on the same UTC day verifies and reuses the existing set. Retention age is measured from the snapshot's UTC timestamp; month/year subtraction clamps to the last valid calendar day where necessary.

```bash
make backup-plan                 # Read-only plan: inventory, tiers, retention
make backup-scheduled            # Run now, verify, promote tiers, then prune expired managed sets
make backup-status               # Last result and available tier directories
make backup-retention-preview    # List eligible expired sets; do not delete
make backup-schedule-install     # Install/update the managed user cron entry
```

The installer records the approved policy in `~/backups/scheduled/policy.json`. An unexpected policy change stops execution for review. The last result is recorded in `last-run.json`; cron output goes to owner-only `backup.log`. Check a run with:

```bash
make backup-status
tail -n 50 ~/backups/scheduled/backup.log
crontab -l
```

Snapshots are built in private staging directories and atomically renamed after verifying archives, member inventories, and checksums. Retention runs only after a successful snapshot and all required tier promotions. Failed or interrupted runs clean up their staging files and preserve prior snapshots. A lock prevents overlapping managed runs. Unknown, incomplete, corrupt, or symlinked sets are retained for operator review; the newest valid set of each tier is always protected.

Retention only touches recognized verified sets under the four managed tier directories. Existing manual backups in `~/backups/` and the existing `~/backups/prune_backups.sh` remain unchanged. That older pruner examines root-level `backup_<timestamp>` files, so it does not apply its 7-day/month-end policy to the nested managed sets.

### Application-code exclusions

Scheduled application archives preserve application logos, favicon, icons, static source assets, templates, source code, migrations, and dependency manifests. Clinical media are excluded by their data directories: `files/` contains configured image/upload/PDF paths and `REMIDIO_Samples/` contains samples. The root `backups/`, `logs/`, `tmp/`, `scratchpad/`, credential/tool folders, nested Git history, virtualenvs, `node_modules`, Flutter build caches, generated `build`/`dist` directories, and Beads runtime databases are excluded. Tracked Beads configuration and issue exports are retained. Standalone root-level database dumps, archive files, data exports, and model-weight artifacts are also omitted. Required SQL source under migration/script directories is retained.

Environment files are omitted from the scheduled application archive because the seven explicitly approved configuration files are already protected in `configuration.tar.gz`. The initial DB/config-only bootstrap is extended with an application archive and reverified; its original database/configuration files remain intact, and the manifest records when application code was added.
