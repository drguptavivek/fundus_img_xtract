# Cloud Object Storage Setup Guide (Global & Project-Scoped)

This guide explains how to configure S3-compatible cloud object storage for **Global** (facility-wide default) and **Project-Specific** storage in Fundus Image Manager.

## Architecture Overview

- **Local-First + Async Cloud Mirror:** Every image, thumbnail, attachment, and split PDF report is written locally first, stripped of EXIF metadata losslessly, and mirrored asynchronously via the `s3_sync` Celery queue. Local copies are retained (no automatic local disk eviction).
- **Global & Project-Scoped Buckets:**
  - **Default Global Storage** (configured by system `admin` under **Admin → S3 Config**): applies automatically to all non-project files, PQC-encrypted cloud database backups, and every project that does not set a custom override.
  - **Per-Project Storage Selection** (configured by system `admin` or a project-wide **`project_admin`** under **Admin → Projects → [Project] → Cloud Object Storage**):
    - Inherit Default Global Storage (default),
    - Select another active Global Storage profile, or
    - Add, test, edit/rotate, and bind a Project-Specific bucket owned exclusively by that project.
  - Changes apply **forward-only**: historical objects remain pinned to their original bucket and stay readable indefinitely, even if the old bucket is later deactivated or archived (`is_readable=true`).
- **Zero-Proxy Presigned Delivery:** Synced web media and split PDFs are served via short-lived time-bucketed **HTTP 307 presigned redirects** (`Cache-Control: private, no-cache` on the redirect, `private, max-age=300` on immutable `.g<gen>` cloud objects). The canvas PII editor loads authorized same-origin local bytes (`?source=local`) so masking never breaks on bucket CORS. The Grader PWA (`/grader/`) Service Worker uses `X-Media-Delivery: url` + direct `no-cors` S3 fetch (with automatic `?source=local` fallback) so `/grader/` gets zero-proxy S3 delivery without requiring S3 bucket CORS configuration. Mobile clients (Flutter native and `/mobile/` Web PWA) also use `X-Media-Delivery: url`, fetching the presigned URL directly without `Authorization` headers and transparently falling back to `?source=local` if direct cloud access or bucket CORS is unavailable (while `X-Media-Delivery: redirect` returns `307` and omitting the header returns raw bytes for legacy builds).

## Supported Providers

| Provider | Default Endpoint | Region Example | Addressing Style | Notes |
|----------|------------------|----------------|------------------|-------|
| **Google Cloud Storage (GCS HMAC)** | `https://storage.googleapis.com` | `asia-south1`, `us-central1`, `auto` | `auto` (use `path` for dotted buckets) | Create a Service Account HMAC key with `Storage Object User` on the bucket. |
| **Amazon S3 (AWS)** | Native AWS regional | `ap-south-1`, `us-east-1` | `auto` | Standard IAM user/role with `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject`, `s3:HeadObject`. |
| **Cloudflare R2** | `https://<account_id>.r2.cloudflarestorage.com` | `auto` | `auto` or `virtual` | Provide your Cloudflare Account ID; R2 API token with Object Read & Write. |
| **Hetzner Object Storage** | `https://<region>.your-objectstorage.com` | `fsn1`, `nbg1`, `hel1` | `auto` | Enter explicit HTTPS endpoint URL. |
| **Backblaze B2** | `https://s3.<region>.backblazeb2.com` | `us-west-004` | `auto` | S3-compatible application key. |
| **DigitalOcean Spaces** | `https://<region>.digitaloceanspaces.com` | `blr1`, `nyc3` | `auto` | Spaces access key & secret. |
| **MinIO / Other S3** | Explicit HTTPS URL | `us-east-1` | `path` | HTTP endpoints are blocked unless `S3_ALLOW_LOCAL_HTTP_ENDPOINTS=true` in dev. |

## Prerequisites

1. Set a 32-byte base64 master encryption key in `deploy.secrets.env`:
   ```bash
   S3_ENCRYPTION_KEY=$(openssl rand -base64 32)
   S3_ENCRYPTION_KEY_ID=k1
   ```
   Keep an offline backup copy of `S3_ENCRYPTION_KEY` alongside your database backup recovery kit.
2. Create your bucket and HMAC / S3 access credentials in your cloud provider.

## Step 1: Configure Default Global Storage (System Admin)

1. Log in as a system `admin` and open **Admin → S3 Config** (`/admin/s3-configs`).
2. Click **Add Storage Configuration**, choose **Scope: Global**, select your provider (e.g., **Google Cloud Storage (HMAC)**), and enter bucket name, region, key prefix (default `eyeimgmgr`), and access/secret keys.
3. Click **Test Connection** to run the live 5-step probe (`PutObject` → `HeadObject` → `GetObject` → live `Presigned GET` → `DeleteObject`).
4. Check **Set as Default Global** and save.

## Step 2: Backfill Existing Local Media (Optional)

Run a dry-run first to inspect object counts and total GiB across all 8 models:

```bash
make script SCRIPT=scripts/backfill_object_storage.py ARGS="--dry-run"
```

Then enqueue batches onto the `s3_sync` Celery worker (or run `--inline --rate-limit 10`):

```bash
make script SCRIPT=scripts/backfill_object_storage.py ARGS="--apply --max-items 5000"
```

Monitor progress and retry failures under **Admin → S3 Sync Dashboard** (`/admin/s3-sync-dashboard`).

## Step 3: Per-Project Storage Selection (System Admin or Project Admin)

1. Open **Admin → Projects** (`/admin/upload-projects`) and select your project.
2. Scroll to **Cloud Object Storage**:
   - Leave **Inherit Default Global Storage** selected to use the facility default, OR
   - Pick any active Global profile, OR
   - Expand **+ Add Project-Specific Cloud Storage**, click **Test Connection**, and click **Create Project Storage** (with *Bind as active storage for new objects immediately* checked).
3. You can test, edit/rotate credentials, deactivate, or archive project-specific profiles directly from the same panel. Once any object references a profile, its bucket/provider/endpoint/prefix become immutable to protect historical object links; credentials remain rotatable at any time.

## Bucket CORS Configuration (Recommended Defense-in-Depth)

Although the PII canvas editor loads same-origin local bytes (`?source=local`), configuring read-only `GET`/`HEAD` CORS on your bucket ensures smooth browser PDF/image viewer interoperability:

### Google Cloud Storage (`cors.json`)
```json
[
  {
    "origin": ["https://your-app-domain.example"],
    "method": ["GET", "HEAD"],
    "responseHeader": ["Content-Type", "Content-Disposition", "ETag", "Cache-Control"],
    "maxAgeSeconds": 3600
  }
]
```
Apply with: `gcloud storage buckets update gs://<bucket-name> --cors-file=cors.json`

### AWS S3 / Cloudflare R2
Allow `GET` and `HEAD` from your application origin(s) with exposed headers `ETag`, `Content-Type`, and `Content-Disposition`.

## Post-Quantum (PQC) Encrypted Cloud Database Backups

For setting up `age >= 1.3.1` hybrid **ML-KEM-768 + X25519** encrypted database backups and cold-restore drills, see [Post-Quantum (PQC) Cloud Backups & Cold Restore](../10-DEVELOP/PQC_Cloud_Backups_and_Cold_Restore.md).
