"""Unified multi-provider S3-compatible client, presigning, and live connection probe.

Configured for AWS S3, Google Cloud Storage (HMAC S3-interop), Cloudflare R2,
Hetzner Object Storage, MinIO, Backblaze B2, DigitalOcean Spaces, and custom
S3-compatible endpoints.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any
from uuid import uuid4

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import ClientError

from utils.log_sanitize import sanitize_log_value

from .dto import ConnectionProbeResultDTO, ConnectionProbeStepDTO, ObjectUploadResultDTO
from .encryption import decrypt_storage_secret
from .exceptions import StorageClientError, StorageConfigError, StorageNotFoundError
from .validation import (
    apply_key_prefix,
    extract_safe_https_origin,
    validate_addressing_style,
    validate_bucket_name,
    validate_endpoint_url,
    validate_key_prefix,
    validate_provider,
    validate_region,
)

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("security.audit")

_CLIENT_CACHE_LOCK = threading.Lock()
_CLIENT_CACHE: dict[tuple[Any, ...], Any] = {}

_PRESIGN_CACHE_LOCK = threading.Lock()
_PRESIGN_CACHE: dict[tuple[Any, ...], tuple[float, str]] = {}
_PRESIGN_CACHE_MAX_ENTRIES = 8192

_MULTIPART_CONFIG = TransferConfig(
    multipart_threshold=16 * 1024 * 1024,
    multipart_chunksize=16 * 1024 * 1024,
    max_concurrency=4,
    use_threads=True,
)


def invalidate_client_cache(config_id: int | None = None) -> None:
    """Clear cached boto3 clients and presigned URLs (all or for one config)."""
    with _CLIENT_CACHE_LOCK:
        if config_id is None:
            _CLIENT_CACHE.clear()
        else:
            for key in [k for k in _CLIENT_CACHE if k[0] == config_id]:
                _CLIENT_CACHE.pop(key, None)
    with _PRESIGN_CACHE_LOCK:
        if config_id is None:
            _PRESIGN_CACHE.clear()
        else:
            for key in [k for k in _PRESIGN_CACHE if k[0] == config_id]:
                _PRESIGN_CACHE.pop(key, None)


def _effective_addressing_style(addressing_style: str, bucket_name: str, endpoint_url: str | None) -> str:
    style = validate_addressing_style(addressing_style)
    if style != "auto":
        return style
    # Dotted buckets over HTTPS fail wildcard TLS certs on virtual-host style.
    if "." in (bucket_name or "") and (endpoint_url is None or endpoint_url.startswith("https://")):
        return "path"
    return "auto"


def _build_botocore_config(addressing_style: str) -> Config:
    s3_opts: dict[str, Any] = {}
    if addressing_style in ("path", "virtual"):
        s3_opts["addressing_style"] = addressing_style
    # Critical for boto3 >= 1.36 with GCS HMAC, Cloudflare R2, Backblaze B2, and MinIO:
    # disables default CRC32/aws-chunked checksum headers that non-AWS endpoints reject.
    return Config(
        signature_version="s3v4",
        s3=s3_opts or None,
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
        connect_timeout=10,
        read_timeout=60,
        retries={"max_attempts": 3, "mode": "standard"},
    )


def create_s3_client_from_creds(
    *,
    access_key: str,
    secret_key: str,
    region: str,
    bucket_name: str = "",
    provider: str = "other",
    endpoint_url: str | None = None,
    provider_account_id: str | None = None,
    addressing_style: str = "auto",
    resolve_dns: bool = False,
):
    """Create a fresh boto3 S3 client from validated plaintext credentials."""
    clean_provider = validate_provider(provider)
    clean_region = validate_region(region, provider=clean_provider)
    normalized_endpoint = validate_endpoint_url(
        endpoint_url,
        provider=clean_provider,
        provider_account_id=provider_account_id,
        resolve_dns=resolve_dns,
    )
    eff_style = _effective_addressing_style(addressing_style, bucket_name, normalized_endpoint)
    kwargs: dict[str, Any] = {
        "aws_access_key_id": access_key,
        "aws_secret_access_key": secret_key,
        "region_name": clean_region,
        "config": _build_botocore_config(eff_style),
    }
    if normalized_endpoint:
        kwargs["endpoint_url"] = normalized_endpoint
    return boto3.client("s3", **kwargs)


def get_s3_client(s3_config) -> Any:
    """Return a cached boto3 S3 client for an ``S3Config`` ORM instance."""
    if s3_config is None:
        raise StorageConfigError("S3Config instance is required.")
    provider = validate_provider(getattr(s3_config, "provider", "other"))
    region = validate_region(getattr(s3_config, "region", ""), provider=provider)
    endpoint_url = validate_endpoint_url(
        getattr(s3_config, "endpoint_url", None),
        provider=provider,
        provider_account_id=getattr(s3_config, "provider_account_id", None),
        resolve_dns=False,
    )
    bucket_name = getattr(s3_config, "bucket_name", "")
    addressing_style = _effective_addressing_style(
        getattr(s3_config, "addressing_style", "auto"),
        bucket_name,
        endpoint_url,
    )
    creds_version = getattr(s3_config, "credentials_version", 1)
    cache_key = (
        getattr(s3_config, "id", None),
        creds_version,
        provider,
        bucket_name,
        region,
        endpoint_url,
        addressing_style,
    )
    if cache_key[0] is not None:
        with _CLIENT_CACHE_LOCK:
            cached = _CLIENT_CACHE.get(cache_key)
            if cached is not None:
                return cached

    legacy_hospital_id = getattr(s3_config, "hospital_id", None)
    access_key = decrypt_storage_secret(
        s3_config.access_key_encrypted,
        purpose="access_key",
        legacy_hospital_id=legacy_hospital_id,
    )
    secret_key = decrypt_storage_secret(
        s3_config.secret_key_encrypted,
        purpose="secret_key",
        legacy_hospital_id=legacy_hospital_id,
    )
    client = boto3.client(
        "s3",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        endpoint_url=endpoint_url,
        config=_build_botocore_config(addressing_style),
    )
    if cache_key[0] is not None:
        with _CLIENT_CACHE_LOCK:
            _CLIENT_CACHE[cache_key] = client
    return client


def full_object_key(s3_config, object_key: str) -> str:
    prefix = getattr(s3_config, "key_prefix", None) or "eyeimgmgr"
    return apply_key_prefix(object_key, key_prefix=prefix)


def put_bytes(
    s3_config,
    *,
    object_key: str,
    data: bytes,
    content_type: str | None = None,
    cache_control: str | None = "private, max-age=300",
    metadata: dict[str, str] | None = None,
    s3_client: Any = None,
) -> ObjectUploadResultDTO:
    """Upload bytes to cloud storage, recording SHA-256 in object metadata."""
    client = s3_client or get_s3_client(s3_config)
    full_key = full_object_key(s3_config, object_key)
    digest = hashlib.sha256(data).hexdigest()
    meta = {str(k): str(v) for k, v in (metadata or {}).items()}
    meta["sha256"] = digest
    put_kwargs: dict[str, Any] = {
        "Bucket": s3_config.bucket_name,
        "Key": full_key,
        "Body": data,
        "Metadata": meta,
    }
    if content_type:
        put_kwargs["ContentType"] = content_type
    if cache_control:
        put_kwargs["CacheControl"] = cache_control
    try:
        response = client.put_object(**put_kwargs)
    except Exception as exc:
        logger.error(
            "OBJECT_STORAGE_PUT_FAILED config_id=%s key=%s error=%s",
            sanitize_log_value(getattr(s3_config, "id", None)),
            sanitize_log_value(full_key),
            sanitize_log_value(exc),
        )
        raise StorageClientError(f"Failed to upload object '{full_key}': {exc}") from exc

    etag = (response.get("ETag") or "").strip('"') or None
    return ObjectUploadResultDTO(
        bucket=s3_config.bucket_name,
        full_key=full_key,
        object_key=object_key,
        size_bytes=len(data),
        sha256=digest,
        etag=etag,
        content_type=content_type,
    )


def upload_file_multipart(
    s3_config,
    *,
    local_path: Path,
    object_key: str,
    content_type: str | None = None,
    cache_control: str | None = None,
    metadata: dict[str, str] | None = None,
    s3_client: Any = None,
) -> ObjectUploadResultDTO:
    """Stream a file of arbitrary size to cloud storage using multipart transfer."""
    client = s3_client or get_s3_client(s3_config)
    full_key = full_object_key(s3_config, object_key)
    hasher = hashlib.sha256()
    size_bytes = 0
    with local_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
            size_bytes += len(chunk)
    digest = hasher.hexdigest()

    extra_args: dict[str, Any] = {
        "Metadata": {**{str(k): str(v) for k, v in (metadata or {}).items()}, "sha256": digest}
    }
    if content_type:
        extra_args["ContentType"] = content_type
    if cache_control:
        extra_args["CacheControl"] = cache_control
    try:
        client.upload_file(
            str(local_path),
            s3_config.bucket_name,
            full_key,
            ExtraArgs=extra_args,
            Config=_MULTIPART_CONFIG,
        )
    except Exception as exc:
        logger.error(
            "OBJECT_STORAGE_MULTIPART_FAILED config_id=%s key=%s error=%s",
            sanitize_log_value(getattr(s3_config, "id", None)),
            sanitize_log_value(full_key),
            sanitize_log_value(exc),
        )
        raise StorageClientError(f"Failed multipart upload '{full_key}': {exc}") from exc

    return ObjectUploadResultDTO(
        bucket=s3_config.bucket_name,
        full_key=full_key,
        object_key=object_key,
        size_bytes=size_bytes,
        sha256=digest,
        content_type=content_type,
    )


def get_bytes(s3_config, *, object_key: str, s3_client: Any = None) -> bytes:
    """Download an object's bytes from cloud storage."""
    client = s3_client or get_s3_client(s3_config)
    full_key = full_object_key(s3_config, object_key)
    try:
        resp = client.get_object(Bucket=s3_config.bucket_name, Key=full_key)
        return resp["Body"].read()
    except ClientError as exc:
        code = str((exc.response or {}).get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound"):
            raise StorageNotFoundError(f"Object not found: {full_key}") from exc
        raise StorageClientError(f"Failed to download '{full_key}': {exc}") from exc
    except Exception as exc:
        raise StorageClientError(f"Failed to download '{full_key}': {exc}") from exc


def head_object(s3_config, *, object_key: str, s3_client: Any = None) -> dict[str, Any] | None:
    """Return object metadata dict if present, or ``None`` on 404/NoSuchKey."""
    client = s3_client or get_s3_client(s3_config)
    full_key = full_object_key(s3_config, object_key)
    try:
        resp = client.head_object(Bucket=s3_config.bucket_name, Key=full_key)
        return {
            "content_length": resp.get("ContentLength"),
            "content_type": resp.get("ContentType"),
            "etag": (resp.get("ETag") or "").strip('"') or None,
            "last_modified": resp.get("LastModified"),
            "metadata": resp.get("Metadata") or {},
        }
    except ClientError as exc:
        code = str((exc.response or {}).get("Error", {}).get("Code", ""))
        status = int((exc.response or {}).get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)
        if code in ("404", "NoSuchKey", "NotFound") or status == 404:
            return None
        raise StorageClientError(f"Failed head_object '{full_key}': {exc}") from exc
    except Exception as exc:
        raise StorageClientError(f"Failed head_object '{full_key}': {exc}") from exc


def delete_object(s3_config, *, object_key: str, s3_client: Any = None) -> bool:
    """Delete a single object idempotently (single DeleteObject works on GCS/AWS/R2/MinIO)."""
    client = s3_client or get_s3_client(s3_config)
    full_key = full_object_key(s3_config, object_key)
    try:
        client.delete_object(Bucket=s3_config.bucket_name, Key=full_key)
        return True
    except ClientError as exc:
        code = str((exc.response or {}).get("Error", {}).get("Code", ""))
        status = int((exc.response or {}).get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)
        if code in ("404", "NoSuchKey", "NotFound") or status == 404:
            return True
        raise StorageClientError(f"Failed delete_object '{full_key}': {exc}") from exc
    except Exception as exc:
        raise StorageClientError(f"Failed delete_object '{full_key}': {exc}") from exc


def generate_presigned_url(
    s3_config,
    *,
    object_key: str,
    expires_in: int = 600,
    response_content_type: str | None = None,
    response_content_disposition: str | None = None,
    use_time_bucket: bool = True,
    s3_client: Any = None,
) -> str:
    """Generate a short-lived SigV4 presigned GET URL.

    When ``use_time_bucket`` is True (default), identical requests within half the
    TTL reuse the same signed URL so browsers can hit their cache for immutable
    generation-scoped objects rather than re-downloading 5-15 MB files on every view.
    """
    ttl = max(60, min(int(expires_in), 900))
    full_key = full_object_key(s3_config, object_key)
    config_id = getattr(s3_config, "id", None)
    creds_version = getattr(s3_config, "credentials_version", 1)

    cache_key = (
        config_id,
        creds_version,
        full_key,
        ttl,
        response_content_type,
        response_content_disposition,
    )
    now = time.monotonic()
    if use_time_bucket and config_id is not None and s3_client is None:
        with _PRESIGN_CACHE_LOCK:
            cached = _PRESIGN_CACHE.get(cache_key)
            if cached is not None and cached[0] > now:
                return cached[1]

    client = s3_client or get_s3_client(s3_config)
    params: dict[str, Any] = {
        "Bucket": s3_config.bucket_name,
        "Key": full_key,
    }
    if response_content_type:
        params["ResponseContentType"] = response_content_type
    if response_content_disposition:
        params["ResponseContentDisposition"] = response_content_disposition

    try:
        url = client.generate_presigned_url("get_object", Params=params, ExpiresIn=ttl)
    except Exception as exc:
        raise StorageClientError(f"Failed to presign '{full_key}': {exc}") from exc

    if use_time_bucket and config_id is not None and s3_client is None:
        # Reuse URL for at most half its TTL (minimum remaining validity >= ttl/2).
        reuse_until = now + max(30, ttl // 2)
        with _PRESIGN_CACHE_LOCK:
            if len(_PRESIGN_CACHE) >= _PRESIGN_CACHE_MAX_ENTRIES:
                _PRESIGN_CACHE.clear()
            _PRESIGN_CACHE[cache_key] = (reuse_until, url)

    audit_logger.debug(
        "OBJECT_STORAGE_PRESIGN config_id=%s scope=%s key=%s ttl=%s",
        sanitize_log_value(config_id),
        sanitize_log_value(getattr(s3_config, "scope", "unknown")),
        sanitize_log_value(full_key),
        ttl,
    )
    return url


def extract_storage_origin(s3_config) -> str | None:
    """Derive the validated ``https://host[:port]`` origin for CSP headers via presign."""
    try:
        sample_url = generate_presigned_url(
            s3_config,
            object_key="_csp_probe",
            expires_in=60,
            use_time_bucket=False,
        )
    except Exception:
        return None
    return extract_safe_https_origin(sample_url)


def probe_connection(
    *,
    provider: str,
    bucket_name: str,
    region: str,
    access_key: str,
    secret_key: str,
    endpoint_url: str | None = None,
    provider_account_id: str | None = None,
    addressing_style: str = "auto",
    key_prefix: str = "eyeimgmgr",
    resolve_dns: bool = True,
) -> ConnectionProbeResultDTO:
    """Execute a real 5-step Put -> Head -> Get -> Presigned-GET -> Delete probe."""
    clean_provider = validate_provider(provider)
    clean_bucket = validate_bucket_name(bucket_name, provider=clean_provider)
    clean_region = validate_region(region, provider=clean_provider)
    clean_prefix = validate_key_prefix(key_prefix)
    normalized_endpoint = validate_endpoint_url(
        endpoint_url,
        provider=clean_provider,
        provider_account_id=provider_account_id,
        resolve_dns=resolve_dns,
    )
    eff_style = _effective_addressing_style(addressing_style, clean_bucket, normalized_endpoint)

    client = create_s3_client_from_creds(
        access_key=access_key,
        secret_key=secret_key,
        region=clean_region,
        bucket_name=clean_bucket,
        provider=clean_provider,
        endpoint_url=normalized_endpoint,
        provider_account_id=provider_account_id,
        addressing_style=eff_style,
        resolve_dns=False,
    )

    probe_key = f"{clean_prefix}/_healthcheck/{uuid4().hex}.txt"
    payload = f"fundus-storage-probe-{uuid4().hex}".encode("utf-8")
    steps: list[ConnectionProbeStepDTO] = []
    diagnostics: list[str] = []
    uploaded = False

    def _run_step(name: str, fn):
        started = time.monotonic()
        try:
            detail = fn()
            steps.append(
                ConnectionProbeStepDTO(
                    step=name,
                    ok=True,
                    detail=detail,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            )
            return True
        except Exception as exc:
            steps.append(
                ConnectionProbeStepDTO(
                    step=name,
                    ok=False,
                    detail=str(exc)[:300],
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            )
            return False

    try:
        # 1. PutObject (verifies write perms + boto3 checksum compatibility)
        def _put():
            client.put_object(
                Bucket=clean_bucket,
                Key=probe_key,
                Body=payload,
                ContentType="text/plain; charset=utf-8",
            )
            return f"Uploaded {len(payload)} bytes to {probe_key}"

        if not _run_step("put_object", _put):
            if "." in clean_bucket and eff_style != "path":
                diagnostics.append("Bucket name contains a dot; try setting addressing_style='path'.")
            return ConnectionProbeResultDTO(
                ok=False,
                provider=clean_provider,
                bucket_name=clean_bucket,
                endpoint_url=normalized_endpoint,
                addressing_style=eff_style,
                steps=tuple(steps),
                error=steps[-1].detail,
                diagnostics=tuple(diagnostics),
            )
        uploaded = True

        # 2. HeadObject
        def _head():
            resp = client.head_object(Bucket=clean_bucket, Key=probe_key)
            return f"ContentLength={resp.get('ContentLength')}"

        if not _run_step("head_object", _head):
            return ConnectionProbeResultDTO(
                ok=False,
                provider=clean_provider,
                bucket_name=clean_bucket,
                endpoint_url=normalized_endpoint,
                addressing_style=eff_style,
                steps=tuple(steps),
                error=steps[-1].detail,
                diagnostics=tuple(diagnostics),
            )

        # 3. GetObject
        def _get():
            resp = client.get_object(Bucket=clean_bucket, Key=probe_key)
            got = resp["Body"].read()
            if got != payload:
                raise StorageClientError("Downloaded probe bytes did not match uploaded payload.")
            return f"Verified {len(got)} bytes round-trip"

        if not _run_step("get_object", _get):
            return ConnectionProbeResultDTO(
                ok=False,
                provider=clean_provider,
                bucket_name=clean_bucket,
                endpoint_url=normalized_endpoint,
                addressing_style=eff_style,
                steps=tuple(steps),
                error=steps[-1].detail,
                diagnostics=tuple(diagnostics),
            )

        # 4. Presigned GET (with ResponseContentDisposition override)
        def _presigned_get():
            url = client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": clean_bucket,
                    "Key": probe_key,
                    "ResponseContentType": "text/plain",
                    "ResponseContentDisposition": 'inline; filename="probe.txt"',
                },
                ExpiresIn=120,
            )
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=15) as resp:
                got = resp.read()
                if resp.status != 200 or got != payload:
                    raise StorageClientError(f"Presigned GET returned status={resp.status} len={len(got)}")
            return "Presigned GET returned 200 with matching bytes"

        if not _run_step("presigned_get", _presigned_get):
            return ConnectionProbeResultDTO(
                ok=False,
                provider=clean_provider,
                bucket_name=clean_bucket,
                endpoint_url=normalized_endpoint,
                addressing_style=eff_style,
                steps=tuple(steps),
                error=steps[-1].detail,
                diagnostics=tuple(diagnostics),
            )
    finally:
        if uploaded:
            _run_step(
                "delete_object",
                lambda: (client.delete_object(Bucket=clean_bucket, Key=probe_key), "Cleaned up probe object")[1],
            )

    all_ok = all(step.ok for step in steps)
    return ConnectionProbeResultDTO(
        ok=all_ok,
        provider=clean_provider,
        bucket_name=clean_bucket,
        endpoint_url=normalized_endpoint,
        addressing_style=eff_style,
        steps=tuple(steps),
        error=None if all_ok else steps[-1].detail,
        diagnostics=tuple(diagnostics),
    )
