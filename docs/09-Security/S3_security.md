# Cloud Object Storage Security & Key Rotation Runbook

## Security Architecture

Fundus Image Manager protects cloud-mirrored ophthalmic images, reports, credentials, and offsite database backups through six defense-in-depth layers:

1. **Credential Encryption at Rest (`object_storage/encryption.py`):**
   - Format: `v2:<kid>:<base64(salt_16B || SecretBox(derived_key).encrypt(plaintext))>`
   - Master key: 32-byte base64 key in `S3_ENCRYPTION_KEY` (never stored in PostgreSQL), identified by `S3_ENCRYPTION_KEY_ID` (default `k1`).
   - Key derivation: per-secret random 16-byte salt with `HKDF-SHA256(ikm=master_key, salt=salt_16B, info=b"fundus-obj-v2|" + purpose)`.
   - **Purpose binding** (`access_key`, `secret_key`, `url_signing_pepper`) prevents ciphertext swapping across database columns.
   - Multi-key decryption ring via `S3_ENCRYPTION_PREVIOUS_KEYS="k1:<b64>,..."` enables zero-downtime master-key rotation while preserving read compatibility with legacy `v1:` hospital-keyed ciphertexts.
2. **SSRF & Endpoint Validation (`object_storage/validation.py`):**
   - Rejects non-HTTPS endpoints (except explicit dev loopback/MinIO when `S3_ALLOW_LOCAL_HTTP_ENDPOINTS=true`).
   - Resolves DNS and blocks private, loopback, link-local, and cloud metadata IPs (`127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `::1`, `fe80::/10`, `fc00::/7`).
3. **RBAC / ABAC & Project Isolation:**
   - **System `admin`**: full access to Global configs, `set-default-global`, all project configs, sync monitoring/retries, and `GET /api/object-storage/encryption/status`.
   - **Project-wide `project_admin`** (`can_manage_project_storage` in `authz/project_access.py`): self-service binding & project-specific config management strictly for their own `project_id`. Denied (`403`) on Global mutations, other projects' configs, `set-default-global`, and global sync endpoints. Site/lab-unit-scoped `project_admin` grants cannot alter whole-project storage bindings.
   - **Secret redaction:** Decrypted `access_key`, `secret_key`, and `url_signing_pepper` are never returned by any API or logged.
4. **Media Delivery, Caching & Dynamic CSP (`object_storage/delivery.py`, `app_init/security_headers.py`):**
   - Authorization always runs in Flask before issuing a short-lived HTTP `307` presigned URL (`Cache-Control: private, no-cache` on the redirect, `private, max-age=300` on immutable `.g<gen>` cloud objects).
   - Canvas PII editor loads authorized same-origin local bytes (`?source=local`) so masking never depends on bucket CORS.
   - `app_init/security_headers.py` dynamically appends validated `https://<host>` origins of readable storage configs to `frame-src` and `connect-src`.
   - Mobile APIs gate `307` redirects behind `X-Media-Delivery: redirect` so clients never forward `Authorization: Bearer` tokens to cloud buckets.
5. **PII Privacy Invariants (INV-1 & INV-2):**
   - Lossless EXIF stripping (`strip_exif_data`) runs before every cloud image upload.
   - `effective_object()` forbids redirecting to an unedited cloud key whenever a local edit exists whose edited variant has not finished syncing.
6. **Post-Quantum Cloud Database Backups (INV-6, `object_storage/backup_sync.py`):**
   - S3/GCS database backups are always encrypted with `age >= 1.3.1` hybrid **ML-KEM-768 + X25519 + STREAM ChaCha20-Poly1305** (`age1pq1...`), verified against `BACKUP_PQC_EXPECTED_FINGERPRINTS` and ciphertext header inspection (`-> mlkem768x25519 `). Local `0700` `.tar.gz` bundles remain untouched.

---

## Key Rotation Runbook (All 4 Key Layers)

| Key Layer | Stored In | Rotation Mechanism | Downtime |
|-----------|-----------|--------------------|----------|
| **1. Master Encryption Key (`S3_ENCRYPTION_KEY`)** | `deploy.secrets.env` + offline vault | Multi-kid keyring (`S3_ENCRYPTION_PREVIOUS_KEYS`) + `scripts/rotate_object_storage_keys.py` | Zero |
| **2. Cloud Provider Access / Secret Keys** | `s3_configs` (encrypted `v2:<kid>:`) | Create new IAM/HMAC key in cloud -> update via UI/API (`credentials_version += 1`) -> revoke old key in cloud | Zero |
| **3. URL Signing Pepper (`url_signing_pepper`)** | `s3_configs` (encrypted `v2:<kid>:`) | `POST /api/object-storage/configs/<id>/rotate-pepper` or hourly `auto_rotate_peppers_task` (24h grace period) | Zero |
| **4. Offline PQC Backup Keys (`age1pq1...`)** | Public file on host + `BACKUP_PQC_EXPECTED_FINGERPRINTS`; private key offline only | Dual-recipient overlap -> verify decrypt -> remove old public recipient (keep old private key offline for old backups!) | Zero |

---

### 1. Rotating the Master Encryption Key (`S3_ENCRYPTION_KEY`)

Use this procedure on a scheduled cadence (e.g., annually) or immediately if `deploy.secrets.env` may have been exposed.

1. **Inspect current status:**
   ```bash
   make object-storage-key-status
   # or via API (admin): GET /api/object-storage/encryption/status
   ```
2. **Generate a new 32-byte base64 master key:**
   ```bash
   make script SCRIPT=scripts/rotate_object_storage_keys.py ARGS="--generate-key"
   ```
   Record the new key ID (e.g. `k2`) and key value in your offline disaster-recovery vault.
3. **Update `deploy.secrets.env` to load BOTH the new active key and the previous key:**
   ```bash
   S3_ENCRYPTION_KEY_ID=k2
   S3_ENCRYPTION_KEY=<new_k2_base64>
   S3_ENCRYPTION_PREVIOUS_KEYS=k1:<old_k1_base64>
   ```
   *(If rotating again later from `k2` -> `k3`, list `k2:<k2_b64>,k1:<k1_b64>` until all secrets are re-encrypted.)*
4. **Restart `web` and Celery workers** so every process loads the updated keyring (`k2` for new writes, `k1`+`k2` for reads).
5. **Dry-run re-encryption** to confirm every secret in `s3_configs` decrypts cleanly:
   ```bash
   make object-storage-rotate-master-key ARGS="--dry-run"
   ```
6. **Apply re-encryption** (re-encrypts all `access_key_encrypted`, `secret_key_encrypted`, `url_signing_pepper`, and `url_signing_pepper_previous` rows under `v2:k2:` with round-trip verification):
   ```bash
   make object-storage-rotate-master-key ARGS="--apply"
   ```
7. **Verify zero legacy secrets remain:**
   ```bash
   make object-storage-key-status
   # Confirm: needs_reencryption_count == 0 and secrets_by_version == {"v2:k2": N}
   ```
8. **Retire old key:** Remove `k1:<old_k1_base64>` from `S3_ENCRYPTION_PREVIOUS_KEYS` in `deploy.secrets.env` and restart `web` / Celery workers. *(Keep an offline copy of `k1` only if you may ever restore an older pre-rotation database backup!)*

---

### 2. Rotating Cloud Provider HMAC / IAM Access & Secret Keys

Zero-downtime rotation for GCS HMAC keys, AWS IAM keys, Cloudflare R2 tokens, Hetzner/MinIO/B2/Spaces keys:

1. **Create a new key pair** in your cloud provider (keep the old key active during cutover).
2. **Test the new credentials** using **Test Connection** (or `POST /api/object-storage/configs/test-draft`) before saving.
3. **Save the new credentials** in **Admin → S3 Config → Edit** (or **Project → Cloud Object Storage → Edit / Rotate Credentials** for project-specific stores, or `PUT /api/object-storage/configs/<id>` with `access_key` and `secret_key`).
   - This works even when `identity_locked=true` (bucket/prefix locked because objects already exist).
   - Saving automatically increments `credentials_version`, invalidates the cached boto3 client and cached presigned URLs in `object_storage/client.py`, and encrypts the new keys under the active `v2:<kid>:`.
4. **Run Test Connection on the saved config** (`POST /api/object-storage/configs/<id>/test`) to confirm live read/write/presign/delete with the new credentials.
5. **Wait 15 minutes** (longer than the 10-minute presigned URL TTL so any in-flight browser/mobile presigned URLs signed with the old key finish naturally).
6. **Deactivate and delete the old key** in your cloud provider console.

---

### 3. Rotating URL Signing Peppers (`url_signing_pepper`)

- **Manual rotation (UI / API):**
  ```http
  POST /api/object-storage/configs/<config_id>/rotate-pepper
  X-CSRFToken: <token>
  ```
  - Generates a fresh 32-byte pepper encrypted under `v2:<active_kid>:`.
  - Preserves the prior encrypted pepper in `url_signing_pepper_previous` for **24 hours** (`PEPPER_GRACE_PERIOD_HOURS`) so already-issued signed links keep working seamlessly.
- **Automated scheduled rotation:** Enable `auto_rotate_pepper`, `rotation_time`, and `rotation_timezone` on the config; Celery Beat's hourly `auto-rotate-peppers-hourly` task rotates eligible non-archived configs automatically.

---

### 4. Rotating Offline Post-Quantum (`age`) Backup Keys

See [Post-Quantum (PQC) Cloud Backups & Cold Restore — Rotating PQC Backup Keys](../10-DEVELOP/PQC_Cloud_Backups_and_Cold_Restore.md#6-rotating-pqc-backup-keys) for the full dual-recipient zero-gap rotation workflow. **Critical rule:** never delete an old offline private key (`AGE-SECRET-KEY-PQ-1...`) until every cloud backup encrypted to that key has aged out of your retention window.

## Related Documentation

- [Cloud Object Storage System](../00-Core/S3_storage_system.md)
- [Cloud Object Storage Administration](../10-ADMIN/S3_administration.md)
- [Post-Quantum (PQC) Cloud Backups & Cold Restore](../10-DEVELOP/PQC_Cloud_Backups_and_Cold_Restore.md)
- [Cloud Object Storage REST API](../API/object-storage/README.md)
