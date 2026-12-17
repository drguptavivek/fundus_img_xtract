"""Temporary compatibility shim delegating to ``object_storage.client``.

New code should import directly from ``object_storage``.
"""
from __future__ import annotations

import logging
from typing import Literal

from models import S3Config
from object_storage.client import (
    create_s3_client_from_creds as _create_client_from_creds,
    generate_presigned_url as _generate_presigned_url,
    get_s3_client as _get_s3_client,
    head_object as _head_object,
)
from object_storage.validation import PROVIDER_DEFAULT_ENDPOINTS

logger = logging.getLogger("s3.storage")
audit_logger = logging.getLogger("security.audit")

Provider = Literal["aws", "gcp", "r2", "hetzner", "minio", "b2", "spaces", "other"]
PROVIDER_ENDPOINTS = dict(PROVIDER_DEFAULT_ENDPOINTS)

TTL_BY_SIZE = [
    (10 * 1024 * 1024, 120),
    (50 * 1024 * 1024, 300),
    (100 * 1024 * 1024, 450),
    (500 * 1024 * 1024, 600),
    (float("inf"), 900),
]
DEFAULT_TTL = 600


def calculate_presigned_url_ttl(file_size_bytes: int | None = None) -> int:
    if file_size_bytes is None:
        return DEFAULT_TTL
    for size_threshold, ttl in TTL_BY_SIZE:
        if file_size_bytes < size_threshold:
            return ttl
    return DEFAULT_TTL


def get_s3_client(s3_config: S3Config):
    try:
        return _get_s3_client(s3_config)
    except Exception as exc:
        raise ValueError(str(exc)) from exc


def create_s3_client_from_creds(
    access_key: str,
    secret_key: str,
    region: str,
    endpoint_url: str | None = None,
    provider: str = "other",
    addressing_style: str = "auto",
    bucket_name: str = "",
    provider_account_id: str | None = None,
):
    try:
        return _create_client_from_creds(
            access_key=access_key,
            secret_key=secret_key,
            region=region,
            bucket_name=bucket_name,
            provider=provider,
            endpoint_url=endpoint_url,
            provider_account_id=provider_account_id,
            addressing_style=addressing_style,
            resolve_dns=False,
        )
    except Exception as exc:
        raise ValueError(str(exc)) from exc


def generate_presigned_url(
    s3_client,
    s3_config: S3Config,
    object_key: str,
    file_size_bytes: int | None = None,
    expires_in: int | None = None,
) -> str:
    if not object_key:
        raise ValueError("object_key cannot be empty")
    if expires_in is None:
        expires_in = calculate_presigned_url_ttl(file_size_bytes)
    elif not 60 <= expires_in <= 900:
        raise ValueError(f"expires_in must be between 60 and 900 seconds, got {expires_in}")
    try:
        return _generate_presigned_url(
            s3_config,
            object_key=object_key,
            expires_in=expires_in,
            use_time_bucket=False,
            s3_client=s3_client,
        )
    except Exception as exc:
        raise ValueError(f"Failed to generate presigned URL: {exc}") from exc


def check_s3_object_exists(s3_client, s3_config: S3Config, object_key: str) -> bool:
    try:
        return _head_object(s3_config, object_key=object_key, s3_client=s3_client) is not None
    except Exception:
        return False


def get_object_metadata(s3_client, s3_config: S3Config, object_key: str) -> dict | None:
    try:
        meta = _head_object(s3_config, object_key=object_key, s3_client=s3_client)
    except Exception:
        return None
    if meta is None:
        return None
    return {
        "size": meta.get("content_length"),
        "content_type": meta.get("content_type"),
        "last_modified": meta.get("last_modified"),
        "etag": meta.get("etag"),
    }
