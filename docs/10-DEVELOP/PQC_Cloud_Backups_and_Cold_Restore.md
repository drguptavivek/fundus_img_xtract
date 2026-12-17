# Post-Quantum (PQC) Encrypted Cloud Database Backups & Cold Restore

This document covers the S3/GCS-only Post-Quantum encrypted backup pipeline implemented in [`object_storage/backup_sync.py`](../../object_storage/backup_sync.py) and hooked into `backup_management/service.py`, `scripts/scheduled_backup.py`, and `scripts/backup_db.py`.

## Security Model (INV-6)

- **Local backups stay fast and unchanged:** Scheduled bundles under `~/backups/scheduled/` and manual backups under `~/backups/` remain `0700` `.tar.gz` archives verified by `SHA256SUMS` / MD5.
- **Cloud backups are ALWAYS Post-Quantum encrypted:** Every file uploaded under `<key_prefix>/backups/` (`database.tar.gz.age`, `configuration.tar.gz.age`, `application.tar.gz.age`, `manifest.json.age`, `SHA256SUMS.age`) is stream-encrypted with **`age >= 1.3.1`** using hybrid **ML-KEM-768 + X25519 + STREAM ChaCha20-Poly1305** (`age1pq1...` recipients).
- **Zero plaintext bypass:** There is no `--no-encrypt` switch and no plaintext upload path. Before any multipart upload, `upload_encrypted_backup_artifact()` verifies that the file ends with `.age` and begins with both `age-encryption.org/v1` and a `-> mlkem768x25519 ` stanza.
- **Out-of-band recipient pinning:** `BACKUP_PQC_EXPECTED_FINGERPRINTS` pins the expected SHA-256 hex fingerprint(s) of the approved `age1pq1...` recipient(s). Tampering with `BACKUP_PQC_RECIPIENTS_FILE` fails closed.
- **Ransomware-resilient retention:** The application **never** deletes objects under `<key_prefix>/backups/`. Configure Object Versioning + Bucket Retention / Lifecycle policies directly in GCS, AWS S3, or Cloudflare R2.

## 1. Prerequisites (`age >= 1.3.1`)

- **Docker containers:** `Dockerfile` installs pinned `age v1.3.1` verified by SHA-256 for both `amd64` and `arm64`.
- **Host machine (for host-executed cron/manual backups):**
  - macOS: `brew install age` (confirm `age --version` is `v1.3.1` or newer).
  - Linux: download `age-v1.3.1-linux-amd64.tar.gz` (SHA-256 `bdc69c09cbdd6cf8b1f333d372a1f58247b3a33146406333e30c0f26e8f51377`) or `arm64` (`c6878a324421b69e3e20b00ba17c04bc5c6dab0030cfe55bf8f68fa8d9e9093a`), verify with `sha256sum`, and install to `/usr/local/bin/`.

## 2. Generating & Safeguarding Offline PQC Keys

Run key generation on an **offline / administrator workstation** (recommended: generate 2 independent keypairs — one primary + one break-glass — and pass both recipients so either private key can decrypt):

```bash
make backup-pqc-keygen ARGS="--identity-out ~/offline_vault/fundus_backup_primary.agekey --recipient-out /tmp/backup_pqc_recipients.txt"
# Optional second break-glass key:
make backup-pqc-keygen ARGS="--identity-out ~/offline_vault/fundus_backup_breakglass.agekey --recipient-out /tmp/backup_pqc_recipients.txt --append-recipient"
```

### Offline Key Custody Checklist
1. **NEVER** store `AGE-SECRET-KEY-PQ-1...` private key files on the production server, in Git, or in the same cloud bucket.
2. Store **two independent offline copies** of the private key(s) + a copy of `S3_ENCRYPTION_KEY` + cloud bucket HMAC/IAM recovery credentials:
   - Copy 1: Encrypted password manager / hardware-backed vault (e.g., 1Password / Bitwarden / KeePassXC).
   - Copy 2: Printed QR/text emergency sheet or encrypted USB kept in a locked physical safe.
3. Copy **only** the public `backup_pqc_recipients.txt` (`age1pq1...` lines) to the server (e.g. `/etc/fundus/backup_pqc_recipients.txt`, mode `0644`).

## 3. Enabling Cloud PQC Backup Sync

In `deploy.config.env` / `deploy.secrets.env`:

```bash
BACKUP_CLOUD_SYNC_ENABLED=true
BACKUP_PQC_RECIPIENTS_FILE=/etc/fundus/backup_pqc_recipients.txt
# Comma-separated SHA-256 hex fingerprints printed by backup-pqc-keygen (16-64 hex chars each):
BACKUP_PQC_EXPECTED_FINGERPRINTS=<fp1_32hex>,<fp2_32hex>
```

Verify configuration before scheduling:

```bash
make backup-pqc-verify
```

Ensure a **Default Global** cloud storage configuration is active in **Admin → S3 Config**.

### Running Backups
- **Scheduled (daily 00:01 UTC):** `make backup-scheduled` (or `uv run scripts/scheduled_backup.py run --cloud-sync`) uploads encrypted `.age` copies under `<key_prefix>/backups/scheduled/<tier>/<period>/`.
- **Manual:** `make backup` with `BACKUP_CLOUD_SYNC_ENABLED=true` or `uv run scripts/backup_db.py --cloud-sync` uploads under `<key_prefix>/backups/manual/<timestamp>/`.

## 4. Bucket-Side Retention & Versioning (Recommended)

- **Google Cloud Storage (GCS):** Enable **Object Versioning** and configure a Lifecycle rule on prefix `<key_prefix>/backups/scheduled/daily/` (e.g., delete noncurrent/old daily versions after 30 days), keeping `weekly/`, `monthly/`, and `yearly/` longer. Consider Bucket Lock / Object Retention for compliance immutability.
- **AWS S3 / Cloudflare R2:** Enable Bucket Versioning + prefix-scoped Lifecycle expiration rules (`<key_prefix>/backups/scheduled/daily/` etc.) and use a write-only / non-delete IAM policy on the `backups/` prefix if using separate credentials.

## 5. Cold-Restore Drill (Disaster Recovery)

1. Download the `.age` files from your cloud bucket (e.g. via `gcloud storage cp`, `aws s3 cp`, or cloud console):
   ```bash
   mkdir -p ~/restore_drill && chmod 700 ~/restore_drill
   # Example with GCS:
   gcloud storage cp "gs://<bucket>/<key_prefix>/backups/scheduled/daily/2026-12-17/*.age" ~/restore_drill/
   ```
2. Decrypt on a trusted host using your offline private key (`age >= 1.3.1`):
   ```bash
   for f in ~/restore_drill/*.age; do
     age -d -i /path/to/offline/fundus_backup_primary.agekey -o "${f%.age}" "$f"
   done
   ```
3. Verify checksums:
   ```bash
   cd ~/restore_drill && sha256sum -c SHA256SUMS
   ```
4. Restore configuration and PostgreSQL database:
   ```bash
   tar -xzf ~/restore_drill/configuration.tar.gz -C /path/to/fundus_img_xtract
   uv run scripts/restore_db.py ~/restore_drill/database.tar.gz
   ```

## 6. Rotating PQC Backup Keys

Use a **zero-gap dual-recipient overlap** when rotating your offline Post-Quantum backup keypair (annually or immediately if a custodian leaves / a private key may have been exposed):

1. **Generate the new PQ keypair offline** and append its public `age1pq1...` recipient to your recipients file:
   ```bash
   make backup-pqc-keygen ARGS="--identity-out ~/offline_vault/fundus_backup_2027.agekey --recipient-out /tmp/backup_pqc_recipients.txt --append-recipient"
   ```
   Store the new private key in **two independent offline locations** before continuing.
2. **Deploy the updated public recipients file** to the host (e.g. `/etc/fundus/backup_pqc_recipients.txt`) and update `BACKUP_PQC_EXPECTED_FINGERPRINTS` in `deploy.secrets.env` to pin **both** the new and (if overlapping) old fingerprints (or only the new fingerprint(s) for an immediate cutover).
3. **Verify before the next scheduled run:**
   ```bash
   make backup-pqc-verify
   ```
4. **Run a backup and perform a decrypt drill** with the **new** offline private key (`age -d -i ~/offline_vault/fundus_backup_2027.agekey ...`) to confirm end-to-end recoverability.
5. **Drop the retired public recipient** from `/etc/fundus/backup_pqc_recipients.txt` and `BACKUP_PQC_EXPECTED_FINGERPRINTS`, then re-run `make backup-pqc-verify`.
6. **Retain the retired private key offline** (labeled with its active date range, e.g., `2026-12 to 2027-12`) until every historical `.age` backup encrypted under that key has aged out of your cloud retention window.

