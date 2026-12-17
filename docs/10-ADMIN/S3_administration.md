# Cloud Object Storage Administration

## Overview

Cloud object storage is organized around **Global** (facility-wide) and **Project-Specific** S3-compatible configurations.

- **System `admin`** manages Global storage configs, the Default Global store, all project configs, sync monitoring/retries, backfill operations, and master encryption key status.
- **Project-wide `project_admin`** (`can_manage_project_storage`) has self-service control over **their own project's** Cloud Object Storage panel inside **Admin → Projects** (`/admin/upload-projects`): they can select Default Global, pick another active Global profile, or add, test, edit/rotate, deactivate, and archive project-specific profiles strictly scoped to their own `project_id`.
- Site/lab-unit-scoped `project_admin` grants, `local_admin`, and operational roles cannot alter Global or whole-project storage bindings.

## Admin Surfaces

| Surface | Route | Access | Purpose |
|---------|-------|--------|---------|
| **Global & All Storage Configs** | `/admin/s3-configs` | System `admin` | Create Global/Project configs, run live 5-step probes, promote Default Global, toggle active, archive |
| **Edit Storage Config** | `/admin/s3-configs/<id>/edit` | System `admin` | Rotate credentials, edit display name/addressing style/flags, rotate signing pepper |
| **Project Cloud Storage Panel** | `/admin/upload-projects` -> Project Workspace | System `admin` & project-wide `project_admin` | Forward-only project binding, project-specific CRUD/test/rotate/archive, per-bucket object counts, binding audit history |
| **Sync Outbox Dashboard** | `/admin/s3-sync-dashboard` | System `admin` | Monitor pending/in-progress/success/failed upload & delete outbox items, retry single or all failed items |

## Storage Identity Immutability & Lifecycle

- **Identity lock (`identity_locked`):** Once any object across the 8 media/report models references a config (`object_count > 0`), its `provider`, `bucket_name`, `endpoint_url`, and `key_prefix` become immutable (returns `409 config_conflict`). Display `name`, `access_key`, `secret_key`, `addressing_style`, `is_active`, `is_readable`, and `allow_pinned_overwrites` remain mutable.
- **Forward-only switching:** Switching a project's storage binding records an append-only `ProjectStorageConfigEvent` row and routes new objects from that timestamp onward to the new bucket. Existing objects remain pinned to their original `s3_config_id` and stay readable.
- **Deactivating (`is_active=False`):** Stops new writes while keeping `is_readable=True`. Deactivating the active Default Global config is rejected (`409`); promote another Global config first. If a project explicitly binds a deactivated config, new writes fail closed (`INV-5`) with a visible `failed` outbox row rather than silently falling back to Global Default.
- **Archiving (`is_archived=True`):** Blocked (`409`) while the config is Default Global or bound to any project. Once unbound, archiving marks `is_active=False` and `is_archived=True` while preserving `is_readable=True` if historical objects still reference it (`INV-3`).

## Operational CLI Commands

### Facility Backfill (Existing Local Files -> Cloud)
```bash
# Dry-run sizing estimate across all 8 models (zero writes)
make script SCRIPT=scripts/backfill_object_storage.py ARGS="--dry-run"

# Enqueue up to 5,000 unsynced files onto Celery s3_sync queue
make script SCRIPT=scripts/backfill_object_storage.py ARGS="--apply --max-items 5000"

# Restrict to one model or project, or run inline with rate limit
make script SCRIPT=scripts/backfill_object_storage.py ARGS="--apply --model dr_report --inline --rate-limit 10"
```

### Master Key & Backup Key Commands
```bash
# Check active/previous master key IDs & DB ciphertext versions
make object-storage-key-status

# Dry-run or apply zero-downtime master key re-encryption
make object-storage-rotate-master-key ARGS="--dry-run"
make object-storage-rotate-master-key ARGS="--apply"

# Generate / verify offline Post-Quantum (age >= 1.3.1) cloud backup keys
make backup-pqc-keygen ARGS="--identity-out ~/offline/backup.agekey --recipient-out /tmp/backup_pqc.pub"
make backup-pqc-verify
```

## Related Documentation

- [Cloud Object Storage System](../00-Core/S3_storage_system.md)
- [Cloud Object Storage Security & Key Rotation](../09-Security/S3_security.md)
- [Cloud Object Storage Sync Outbox & Tracking](../16-NewFeature/S3/S3_sync_tracking.md)
- [Cloud Object Storage Setup Guide](../user-guide/s3-storage-setup.md)
- [Cloud Object Storage REST API](../API/object-storage/README.md)
