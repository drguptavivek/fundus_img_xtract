"""Multi-provider storage configuration validation and SSRF protection.

Supports AWS S3, Google Cloud Storage (HMAC), Cloudflare R2, Hetzner Object
Storage, MinIO, Backblaze B2, DigitalOcean Spaces, and standard S3-compatible
endpoints without rejecting valid provider bucket/region conventions.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
from typing import Final
from urllib.parse import urlparse

from .exceptions import StorageValidationError

SUPPORTED_PROVIDERS: Final[frozenset[str]] = frozenset(
    {"aws", "gcp", "r2", "hetzner", "minio", "b2", "spaces", "other"}
)
SUPPORTED_SCOPES: Final[frozenset[str]] = frozenset({"global", "project"})
SUPPORTED_ADDRESSING_STYLES: Final[frozenset[str]] = frozenset({"auto", "virtual", "path"})
SUPPORTED_FALLBACK_POLICIES: Final[frozenset[str]] = frozenset({"never", "always"})

PROVIDER_DEFAULT_ENDPOINTS: Final[dict[str, str | None]] = {
    "aws": None,  # boto3 uses standard regional AWS S3 endpoint
    "gcp": "https://storage.googleapis.com",
    "r2": "https://{account_id}.r2.cloudflarestorage.com",
    "hetzner": None,
    "minio": None,
    "b2": None,
    "spaces": None,
    "other": None,
}

# Broad bucket name pattern covering AWS, GCS (allows '_' and '.'), R2, MinIO, B2, etc.
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")
_REGION_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_PREFIX_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9/._-]{0,119}$")
_ACCOUNT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,128}$")
_SAFE_KEY_CHARS_RE = re.compile(r"^[a-zA-Z0-9/._\-+=@:, ]+$")


def allow_local_http_endpoints() -> bool:
    """True only when local HTTP/private S3 endpoints (e.g. dev MinIO) are explicitly enabled."""
    return str(os.getenv("S3_ALLOW_LOCAL_HTTP_ENDPOINTS", "false")).strip().lower() in (
        "1",
        "true",
        "yes",
    )


def validate_scope(scope: str) -> str:
    cleaned = (scope or "").strip().lower()
    if cleaned not in SUPPORTED_SCOPES:
        raise StorageValidationError(f"Scope must be one of {sorted(SUPPORTED_SCOPES)}; got {scope!r}.")
    return cleaned


def validate_provider(provider: str) -> str:
    cleaned = (provider or "").strip().lower()
    if cleaned not in SUPPORTED_PROVIDERS:
        raise StorageValidationError(f"Provider must be one of {sorted(SUPPORTED_PROVIDERS)}; got {provider!r}.")
    return cleaned


def validate_addressing_style(style: str | None) -> str:
    cleaned = (style or "auto").strip().lower()
    if cleaned not in SUPPORTED_ADDRESSING_STYLES:
        raise StorageValidationError(
            f"Addressing style must be one of {sorted(SUPPORTED_ADDRESSING_STYLES)}; got {style!r}."
        )
    return cleaned


def validate_bucket_name(bucket_name: str, *, provider: str = "other") -> str:
    """Validate bucket names across AWS, GCS, R2, MinIO, and S3-compatible providers."""
    cleaned = (bucket_name or "").strip()
    if not cleaned:
        raise StorageValidationError("Bucket name is required.")
    if len(cleaned) < 3 or len(cleaned) > 63:
        raise StorageValidationError("Bucket name must be between 3 and 63 characters.")
    if not _BUCKET_RE.match(cleaned):
        raise StorageValidationError(
            "Bucket name must use lowercase letters, digits, hyphens, underscores, or dots, "
            "and start/end with a letter or digit."
        )
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise StorageValidationError("Bucket name must not contain path traversal or slashes.")
    try:
        ipaddress.ip_address(cleaned)
        raise StorageValidationError("Bucket name must not be an IP address.")
    except ValueError:
        pass
    # AWS/R2 disallow underscores in bucket names; GCS and MinIO allow them.
    if provider in ("aws", "r2") and "_" in cleaned:
        raise StorageValidationError(f"Provider '{provider}' does not allow underscores in bucket names.")
    return cleaned


def validate_region(region: str, *, provider: str = "other") -> str:
    cleaned = (region or "").strip()
    if not cleaned:
        if provider in ("r2", "gcp", "minio"):
            return "auto"
        raise StorageValidationError("Region is required.")
    if not _REGION_RE.match(cleaned):
        raise StorageValidationError(
            "Region must be 1-64 characters of letters, digits, hyphens, underscores, or dots."
        )
    return cleaned


def validate_key_prefix(prefix: str | None, *, default: str = "eyeimgmgr") -> str:
    cleaned = (prefix if prefix is not None else default).strip().strip("/")
    if not cleaned:
        return default
    if ".." in cleaned or "\\" in cleaned or "//" in cleaned:
        raise StorageValidationError("Key prefix must not contain '..', backslashes, or empty segments.")
    if not _PREFIX_RE.match(cleaned):
        raise StorageValidationError(
            "Key prefix must be 1-120 safe characters (letters, digits, '/', '.', '_', '-')."
        )
    return cleaned


def validate_provider_account_id(account_id: str | None) -> str | None:
    cleaned = (account_id or "").strip()
    if not cleaned:
        return None
    if not _ACCOUNT_ID_RE.match(cleaned):
        raise StorageValidationError("Provider account ID must be 3-128 alphanumeric, hyphen, or underscore characters.")
    return cleaned


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_endpoint_url(
    endpoint_url: str | None,
    *,
    provider: str = "other",
    provider_account_id: str | None = None,
    resolve_dns: bool = False,
) -> str | None:
    """Validate and normalize an S3-compatible endpoint URL with SSRF defenses."""
    cleaned = (endpoint_url or "").strip().rstrip("/")
    if not cleaned:
        if provider == "gcp":
            return PROVIDER_DEFAULT_ENDPOINTS["gcp"]
        if provider == "r2":
            acct = validate_provider_account_id(provider_account_id)
            if not acct:
                raise StorageValidationError(
                    "Cloudflare R2 requires either an explicit endpoint_url or provider_account_id."
                )
            return f"https://{acct}.r2.cloudflarestorage.com"
        if provider == "aws":
            return None
        raise StorageValidationError(f"Provider '{provider}' requires an explicit endpoint_url.")

    if any(ch in cleaned for ch in (" ", "\t", "\r", "\n", ";", ",", "*")):
        raise StorageValidationError("Endpoint URL contains forbidden whitespace or delimiter characters.")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise StorageValidationError("Endpoint URL must use https:// (or http:// only in allowed local dev).")
    if parsed.username or parsed.password:
        raise StorageValidationError("Endpoint URL must not embed credentials.")
    if parsed.query or parsed.fragment:
        raise StorageValidationError("Endpoint URL must not contain query parameters or fragments.")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise StorageValidationError("Endpoint URL must include a valid hostname.")

    allow_local = allow_local_http_endpoints()
    if scheme == "http" and not allow_local:
        raise StorageValidationError(
            "Plain HTTP endpoint URLs are blocked. Use https:// (or set S3_ALLOW_LOCAL_HTTP_ENDPOINTS=true in dev)."
        )

    # Reject literal private/loopback/link-local/metadata IPs unless explicitly allowed in dev
    if not allow_local:
        if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local"):
            raise StorageValidationError("Loopback/local hostnames are blocked for cloud storage endpoints.")
        try:
            literal_ip = ipaddress.ip_address(hostname)
        except ValueError:
            literal_ip = None
        if literal_ip is not None and _is_forbidden_ip(literal_ip):
            raise StorageValidationError(f"Endpoint IP address '{hostname}' is not allowed (private/link-local/metadata).")

        if resolve_dns:
            try:
                infos = socket.getaddrinfo(hostname, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
            except OSError as exc:
                raise StorageValidationError(f"Unable to resolve endpoint hostname '{hostname}': {exc}") from exc
            for _family, _socktype, _proto, _canon, sockaddr in infos:
                resolved_ip = ipaddress.ip_address(sockaddr[0])
                if _is_forbidden_ip(resolved_ip):
                    raise StorageValidationError(
                        f"Endpoint hostname '{hostname}' resolved to disallowed IP '{resolved_ip}'."
                    )

    # Rebuild normalized origin + optional clean path
    netloc = hostname if parsed.port is None else f"{hostname}:{parsed.port}"
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def validate_object_key(object_key: str) -> str:
    """Validate an unprefixed relative S3 object key (no path traversal or control chars)."""
    cleaned = (object_key or "").strip().lstrip("/")
    if not cleaned:
        raise StorageValidationError("Object key must not be empty.")
    if len(cleaned) > 500:
        raise StorageValidationError("Object key exceeds 500 character limit.")
    if "\\" in cleaned or "//" in cleaned or ".." in cleaned.split("/"):
        raise StorageValidationError(f"Unsafe object key: {object_key!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise StorageValidationError("Object key contains control characters.")
    if not _SAFE_KEY_CHARS_RE.match(cleaned):
        raise StorageValidationError(f"Object key contains unsupported characters: {object_key!r}")
    return cleaned


def apply_key_prefix(object_key: str, *, key_prefix: str = "eyeimgmgr") -> str:
    """Prepend config key prefix idempotently without double-prefixing."""
    clean_key = validate_object_key(object_key)
    clean_prefix = validate_key_prefix(key_prefix)
    prefix_with_slash = f"{clean_prefix}/"
    if clean_key.startswith(prefix_with_slash):
        return clean_key
    return f"{prefix_with_slash}{clean_key}"


def extract_safe_https_origin(url: str) -> str | None:
    """Extract a validated ``https://host[:port]`` CSP origin from a URL, or None."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    if (parsed.scheme or "").lower() != "https" or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if any(ch in host for ch in (";", ",", "*", " ", "\t", "\r", "\n")):
        return None
    return f"https://{host}:{parsed.port}" if parsed.port else f"https://{host}"
