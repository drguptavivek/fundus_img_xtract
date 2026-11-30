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
