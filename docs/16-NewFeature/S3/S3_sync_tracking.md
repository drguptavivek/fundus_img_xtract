# Cloud Object Storage Sync Outbox & Tracking

## Overview

Cloud mirroring uses a **transactional outbox** table (`s3_sync_status`) managed by [`object_storage/sync_service.py`](../../../object_storage/sync_service.py) and executed asynchronously on the Celery `s3_sync` queue (`celery-general-worker`) via [`celery_tasks/tasks/s3_tasks.py`](../../../celery_tasks/tasks/s3_tasks.py).

## Data Model (`S3SyncStatus`)

| Column | Purpose |
|--------|---------|
| `file_type`, `file_id`, `variant` | Polymorphic target across all 8 models (`encounter_set_image`, `encounter_set_attachment`, `direct_upload`, `encounter_file`, `encounter_file_pdf`, `dr_report`, `glaucoma_report`, `amd_report`) and variants (`original`, `edited`, `thumbnail`, `edited_thumbnail`) |
| `operation` | `'upload'` or `'delete'` |
| `target_generation` | Monotonic generation fence (`s3_sync_generation`) preventing stale overwrites |
| `object_key` | Relative cloud key (e.g. `files/encounter_sets/.../img.g2.jpg`); required for durable `'delete'` rows |
| `content_sha256` | SHA-256 digest of uploaded bytes (also recorded in `x-amz-meta-sha256`) |
| `s3_config_id`, `project_id` | Target storage profile and owning project |
| `status` | `'pending'`, `'in_progress'`, `'success'`, `'failed'` (enforced by `ck_s3_sync_status`) |
| `attempt_count`, `last_attempt_at`, `last_error`, `synced_at` | Retry state and diagnostics |

**Unique indexes:**
- `ix_s3_sync_upload_unique`: `UNIQUE (file_type, file_id, variant) WHERE operation = 'upload'` — re-uploads on edits/repulls upsert the existing upload status row instead of bloating the table.
- `ix_s3_sync_delete_unique`: `UNIQUE (s3_config_id, object_key) WHERE operation = 'delete' AND status IN ('pending', 'in_progress')`.

## Execution Lifecycle

### Upload (`enqueue_sync` -> `sync_media_object_task` -> `execute_sync_upload`)
1. Inside the caller's DB transaction, `enqueue_sync()` resolves the write config (`resolve_write_config`, failing closed on inactive explicit project bindings with a visible `failed` row), pins `row.s3_config_id` via compare-and-set (`WHERE s3_config_id IS NULL`), bumps `s3_sync_generation` if overwriting/editing, upserts the `pending` outbox row, and registers an `after_commit` hook to dispatch `sync_media_object_task.delay(sync_id)`.
2. In the worker, `execute_sync_upload()` loads the local file, runs lossless `strip_exif_data()` on images (**INV-1**), uploads to the immutable `.g<target_generation>` key (`CacheControl: private, max-age=300`), and conditionally publishes:
   ```sql
   UPDATE <table> SET <key_col> = :new_key, s3_config_id = :cfg_id
   WHERE id = :file_id AND s3_sync_generation = :target_generation
   ```
3. If `rowcount == 0` (lost race to a newer edit/repull, or row deleted/excluded mid-upload), the worker immediately calls single `DeleteObject` on the unpublished key so zero orphans leak.
4. If published and an older key existed for that variant, the worker enqueues a durable `operation='delete'` outbox row for the superseded generation.

### Delete (`enqueue_delete` / `enqueue_delete_for_row` -> `delete_s3_object_task`)
- Written inside the **same DB transaction** before hard-deleting source rows (`direct_uploads/dashboard.py`, `screenings/routes.py`) or when clearing edited variants on `restore_original`.
- Executes single `DeleteObject` (GCS-compatible; never batch `DeleteObjects`) and treats `404`/`NoSuchKey` as idempotent success.

### Periodic Outbox Sweeper (Celery Beat)
- `s3-sync-outbox-sweeper-15m` runs every 15 minutes (`celery_tasks.tasks.s3_tasks.sweep_s3_sync_outbox_task`), dispatching stale `pending` rows (e.g. if Redis was momentarily unavailable at commit time) and retrying `failed` rows with `attempt_count < 5`.

## Monitoring & Retry API / Dashboard

- **Dashboard:** `GET /admin/s3-sync-dashboard` (system `admin` only)
- **REST APIs:**
  - `GET /api/object-storage/sync/stats?s3_config_id=<id>&project_id=<id>`
  - `GET /api/object-storage/sync/items?s3_config_id=<id>&project_id=<id>&status=failed&operation=upload&limit=100&offset=0`
  - `POST /api/object-storage/sync/<sync_id>/retry`
  - `POST /api/object-storage/sync/retry-all-failed`

## Related Documentation

- [Cloud Object Storage System](../../00-Core/S3_storage_system.md)
- [Cloud Object Storage Administration](../../10-ADMIN/S3_administration.md)
- [Cloud Object Storage Security & Key Rotation](../../09-Security/S3_security.md)
- [Cloud Object Storage REST API](../../API/object-storage/README.md)
