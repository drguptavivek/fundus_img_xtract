# Cloud Object Storage System (Global & Project-Scoped)

## Overview

Fundus Image Manager uses a **local-first + async cloud mirror** object storage architecture implemented in the cohesive [`object_storage/`](../../object_storage/) package.

- **Local durability:** Every image, thumbnail, attachment, and split PDF report is written to local disk first and retained locally (no automatic local eviction).
- **Global + Project-Scoped buckets:**
  - **Global configs (`scope='global'`)** are managed by system `admin` users; at most one active config is marked `is_default_global = TRUE` (enforced by a PostgreSQL partial unique index). It serves non-project media, S3-only Post-Quantum encrypted database backups, and all projects without an explicit override.
  - **Project configs (`scope='project'`)** belong to one `project_id` and may be created/managed by system `admin` or a project-wide `project_admin`.
  - **Forward-only project bindings (`project_storage_configs` + `project_storage_config_events`)**: changing a project's storage binding routes new objects from that timestamp onward without migrating historical objects. Every media/report row pins its own `s3_config_id` at first sync and remains readable indefinitely even if that config is later deactivated or archived (`is_readable = TRUE`).
- **Multi-provider S3 compatibility:** Works with Google Cloud Storage (HMAC), AWS S3, Cloudflare R2, Hetzner Object Storage, Backblaze B2, DigitalOcean Spaces, MinIO, and other S3v4 endpoints (`request_checksum_calculation="when_required"`, `response_checksum_validation="when_required"`, single `DeleteObject` calls, never hardcoding `ServerSideEncryption='AES256'`).

## Deep Package Structure (`object_storage/`)

| Module | Responsibility |
|--------|----------------|
| `object_storage/models.py` | `ProjectStorageConfig` & append-only `ProjectStorageConfigEvent` ORM models |
| `object_storage/dto.py` | Frozen typed DTOs (`StorageConfigDTO`, `ProjectStorageBindingDTO`, `EffectiveObjectDTO`, `ConnectionProbeResultDTO`, `EncryptionKeyStatusDTO`, `MasterKeyRotationResultDTO`, `PepperRotationResultDTO`, PQC backup DTOs) |
| `object_storage/exceptions.py` | Typed domain exceptions (`StorageValidationError`, `StorageEncryptionError`, `StorageConfigError`, `StorageInactiveBindingError`, `StorageNotFoundError`, `StorageClientError`, `BackupEncryptionError`) |
| `object_storage/encryption.py` | `v2:<kid>:` HKDF-SHA256 + NaCl SecretBox encryption with field purpose binding, multi-key ring (`S3_ENCRYPTION_PREVIOUS_KEYS`), and legacy `v1:` read compatibility |
| `object_storage/key_rotation.py` | Zero-downtime master key re-encryption (`rotate_master_key_secrets`), keyring inspection (`get_encryption_key_status`), and `v2:` URL signing pepper rotation (`rotate_signing_pepper`) |
| `object_storage/validation.py` | Provider defaults, bucket/region/prefix validation, and SSRF IP/DNS blocking |
| `object_storage/client.py` | Cached boto3 S3 client (`(config_id, credentials_version)`), time-bucketed presigned URLs, 16 MiB multipart uploads, and live 5-step connection probe |
| `object_storage/resolver.py` | `resolve_write_config()` (INV-5 fail-closed), `resolve_read_config()` (INV-3 `is_readable`), `effective_object()` (INV-2 edited-key guard), `build_generation_key()`, and cached CSP origins |
| `object_storage/service.py` | CRUD, 8-model object counts, storage identity immutability (`identity_locked`), atomic default-global promotion, archiving, project bindings, and sync stats/retries |
| `object_storage/sync_service.py` | Transactional outbox (`enqueue_sync`, `enqueue_delete`, `enqueue_delete_for_row`, `cancel_pending_uploads_for_row`), generation-fenced worker upload with INV-1 EXIF strip & orphan cleanup, outbox sweeper, and 8-model backfill |
| `object_storage/delivery.py` | Unified HTTP 307 presigned redirect delivery (`try_presigned_redirect`, `should_force_local_delivery`) supporting `?source=local` and mobile `X-Media-Delivery: redirect` |
| `object_storage/backup_sync.py` | Fail-closed S3-only Post-Quantum (`age >= 1.3.1` ML-KEM-768 + X25519) encrypted database backup pipeline |

## Covered Models (All 8 Media & Report Types)

| `file_type` | ORM Model | Variants Synced |
|-------------|-----------|-----------------|
| `encounter_set_image` | `EncounterSetImage` | `original`, `edited`, `thumbnail`, `edited_thumbnail` |
| `encounter_set_attachment` | `EncounterSetAttachment` | `original` |
| `direct_upload` | `DirectImageUpload` | `original`, `edited`, `thumbnail`, `edited_thumbnail` |
| `encounter_file` | `EncounterFile` | `original`, `thumbnail` |
| `encounter_file_pdf` | `EncounterFilePDF` | `original` |
| `dr_report` | `DiabeticRetinopathyReport` | `original` (split DR PDF) |
| `glaucoma_report` | `GlaucomaReport` | `original` (split Glaucoma PDF) |
| `amd_report` | `AMDReport` | `original` (split AMD PDF) |

Reserved namespace: `<key_prefix>/backups/` (PQC `.age` database backups) and `<key_prefix>/analytics/` (future DuckDB exports).

## Core Safety Invariants (INV-1 through INV-6)

1. **INV-1 (Zero EXIF PII in Cloud):** Worker runs lossless `strip_exif_data()` on every image before uploading.
2. **INV-2 (Zero Unedited PII Leak):** `effective_object()` never falls back to an unedited cloud key when `edited_filename` exists locally without a synced `s3_object_key_edited` / `s3_object_key_edited_thumbnail`.
3. **INV-3 (Historical Readability):** `resolve_read_config()` checks `is_readable` (never `is_active`), and archiving a referenced config preserves `is_readable = TRUE`.
4. **INV-4 (Immutable Generation Keys & Clean Races):** Keys use `.g<generation>` suffixes (`<rel_dir>/<stem>.g<gen><ext>`). Worker publishes conditionally on `WHERE id = :id AND s3_sync_generation = :target_generation` and immediately deletes any uploaded key that loses a race.
5. **INV-5 (Fail-Closed Explicit Project Bindings):** If a project explicitly binds an inactive/archived config, `resolve_write_config()` raises `StorageInactiveBindingError` and records a visible `failed` outbox row instead of silently falling back to Global Default.
6. **INV-6 (Zero Plaintext Cloud Backups):** Cloud database backups are always PQC-encrypted with `age >= 1.3.1` (`age1pq1...`, pinned via `BACKUP_PQC_EXPECTED_FINGERPRINTS`, verified `mlkem768x25519` header); local `0700` `.tar.gz` bundles remain untouched.

## Lifecycle Semantics

- **Refreshes / Overwrites (`image_repull`, IITK `update_files`/rename):** Bump `s3_sync_generation`, upload new `.g<gen>` object, conditionally publish, and asynchronously delete the superseded key.
- **Edits & Restores:** Saving an edit clears `s3_object_key_edited*` + bumps generation; restoring original clears & deletes `s3_object_key_edited*` and re-syncs the regenerated original thumbnail.
- **Restorable EncounterSet Exclusion:** Retains already-uploaded cloud objects in place (no quarantine move/delete), cancels pending upload outbox rows, and re-enqueues unsynced variants on restore.
- **Project Migration (`remidio_encounter_migration`):** Retains objects pinned to their original bucket (no cross-bucket copy).
- **Hard Deletes:** Enqueue durable `operation='delete'` outbox rows inside the same DB transaction before deleting source rows.

## Related Documentation

- [Cloud Object Storage Security & Key Rotation](../09-Security/S3_security.md)
- [Cloud Object Storage Administration](../10-ADMIN/S3_administration.md)
- [Cloud Object Storage Sync Outbox & Tracking](../16-NewFeature/S3/S3_sync_tracking.md)
- [Cloud Object Storage Setup Guide](../user-guide/s3-storage-setup.md)
- [Post-Quantum (PQC) Cloud Backups & Cold Restore](../10-DEVELOP/PQC_Cloud_Backups_and_Cold_Restore.md)
- [Cloud Object Storage REST API](../API/object-storage/README.md)
