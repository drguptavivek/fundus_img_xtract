# Object Storage API (`/api/object-storage/*` & `/api/projects/<project_id>/storage-config`)

RESTful JSON API for managing **Global** and **Project-Scoped** S3-compatible cloud object storage configurations (AWS S3, Google Cloud Storage HMAC, Cloudflare R2, Hetzner, MinIO, Backblaze B2, DigitalOcean Spaces, and custom S3-compatible providers), project forward-only storage bindings, live 5-step connection probes, and sync outbox monitoring/retries.

## Authentication, Authorization & CSRF
- **Auth:** Authenticated session (`@login_required`).
  - **System `admin`:** Full access to all global and project-scoped configs, `set-default-global`, project bindings, and `/api/object-storage/sync/*` monitoring/retries.
  - **Project-wide `project_admin` (`can_manage_project_storage`):** Self-service access scoped strictly to their own project(s):
    - Can `GET`/`PUT`/`POST /api/projects/<project_id>/storage-config` (bind Default Global, any active Global profile, or their project's own profiles).
    - Can `GET /api/object-storage/configs?project_id=<project_id>` (active Global choices + own project's configs).
    - Can `POST /api/object-storage/configs` with `scope="project"` and their authorized `project_id`, `POST /api/object-storage/configs/test-draft` (with `project_id`), and `GET`/`PUT`/`POST` `/test`, `/toggle-active`, `/archive` on their own project's `scope="project"` configs.
    - Denied (`403`) on Global config creation/modification, `set-default-global`, other projects' configs, and `/api/object-storage/sync/*`. Site/lab-unit-scoped `project_admin` grants are also denied whole-project storage changes (`403`).
- **CSRF:** Required on all `POST`/`PUT` requests via `X-CSRFToken` header or `csrf_token` form field.
- **Secret handling:** Decrypted `access_key`, `secret_key`, and `url_signing_pepper` are **never** returned in any API response.
- **Immutability:** Once any object references a storage config (`identity_locked: true`), `provider`, `bucket_name`, `endpoint_url`, and `key_prefix` become immutable (returns `409 config_conflict`). Credentials (`access_key`/`secret_key`), display `name`, `addressing_style`, `is_active`, `is_readable`, and `allow_pinned_overwrites` remain mutable.

## Endpoints

### 1. List Storage Configs
`GET /api/object-storage/configs?scope=global|project&project_id=<id>&include_archived=false`

Returns `{ "success": true, "configs": [StorageConfigDTO, ...] }`. Each DTO includes `object_count` (across all 8 media/report models) and `identity_locked`.

### 2. Create Storage Config
`POST /api/object-storage/configs`

Request body (JSON or form):
```json
{
  "scope": "global",
  "name": "Facility GCS Primary",
  "provider": "gcp",
  "bucket_name": "my-fundus-gcs-bucket",
  "region": "asia-south1",
  "endpoint_url": "https://storage.googleapis.com",
  "key_prefix": "eyeimgmgr",
  "addressing_style": "auto",
  "access_key": "GOOG1E...",
  "secret_key": "...",
  "is_active": true,
  "set_default_global": true
}
```
For a project-specific config, set `"scope": "project"`, `"project_id": 4`, and optionally `"bind_to_project": true`.

- `201 Created` on success.
- `400 validation_error` on invalid bucket/region/SSRF-blocked endpoint/missing credentials.
- `409 config_conflict` on duplicate active name within scope.

### 3. Get / Update Storage Config
- `GET /api/object-storage/configs/<config_id>` -> returns `config` + `object_breakdown` across all 8 models (`encounter_set_image`, `encounter_set_attachment`, `direct_upload`, `encounter_file`, `encounter_file_pdf`, `dr_report`, `glaucoma_report`, `amd_report`).
- `PUT /api/object-storage/configs/<config_id>` (also accepts `POST` for form/HTMX) -> updates mutable fields; blank `access_key`/`secret_key` preserves existing encrypted credentials.

### 4. Live 5-Step Connection Probe
- `POST /api/object-storage/configs/test-draft` (unsaved credentials)
- `POST /api/object-storage/configs/<config_id>/test` (saved config)

Executes `put_object` -> `head_object` -> `get_object` -> `presigned_get` -> `delete_object` under `<key_prefix>/_healthcheck/<uuid>.txt`. Returns `200` when all steps succeed, `400` with per-step failure diagnostics otherwise.

### 5. Lifecycle & Key Rotation Actions
- `POST /api/object-storage/configs/<config_id>/set-default-global` — Atomically promotes an active Global config as the sole default global store (system `admin` only).
- `POST /api/object-storage/configs/<config_id>/toggle-active` — Toggles new-write eligibility (`is_active`) while keeping `is_readable=true` so historical objects remain readable (rejects deactivating the default global config with `409`).
- `POST /api/object-storage/configs/<config_id>/archive` — Archives an unbound, non-default config while keeping `is_readable=true` if historical objects reference it.
- `POST /api/object-storage/configs/<config_id>/rotate-pepper` — Rotates the config's `v2:<kid>:` HMAC URL-signing pepper while keeping the prior pepper valid for a 24-hour grace period (`admin` or authorized project-wide `project_admin` for own project configs).
- `GET /api/object-storage/encryption/status` — Returns non-secret master encryption keyring status (`active_key_id`, `previous_key_ids`, `secrets_by_version`, `needs_reencryption_count`) for zero-downtime `S3_ENCRYPTION_KEY` rotation (system `admin` only).

### 6. Project Storage Binding (Forward-Only)
- `GET /api/projects/<project_id>/storage-config` — Returns `project_storage_binding`, `global_storage_configs`, `project_storage_configs`, `project_storage_breakdown` (per-bucket historical counts), and `project_storage_history` (append-only audit log).
- `PUT /api/projects/<project_id>/storage-config` (also accepts `POST` for `data-json-api-htmx`) — Body: `{"s3_config_id": null | <id>, "reason": "..."}`. Setting `null` / `"default_global"` inherits the active default Global config; setting an active Global or Project-owned config routes new objects going forward to that bucket while keeping older objects readable in their original bucket.

### 7. Sync Outbox Monitoring & Retries
- `GET /api/object-storage/sync/stats?s3_config_id=<id>&project_id=<id>`
- `GET /api/object-storage/sync/items?s3_config_id=<id>&project_id=<id>&status=failed&operation=upload&limit=100&offset=0`
- `POST /api/object-storage/sync/<sync_id>/retry`
- `POST /api/object-storage/sync/retry-all-failed`
