"""Unified presigned-URL HTTP 307 media/report delivery helper (web + mobile).

Enforces:
- **INV-2 (`effective_object`)**: Never redirects to an unedited cloud key when a
  local edit exists whose edited variant has not yet finished syncing.
- **INV-3 (`resolve_read_config`)**: Checks ``is_readable`` (never ``is_active``)
  so historical objects in deactivated or archived buckets remain readable.
- **Time-bucketed caching**: Delegates to ``object_storage.client.generate_presigned_url``
  (5-minute bucketed URLs with 10-minute signature TTL) while setting
  ``Cache-Control: private, no-cache`` on the 307 redirect so Flask revalidates
  authorization on every view without re-downloading bytes on cached cloud URLs.
- **Canvas editor & mobile compatibility**:
  - ``?source=local`` skips cloud redirect and serves authorized local bytes.
  - Mobile endpoints gate 307 redirects behind ``X-Media-Delivery: redirect`` so
    legacy app builds continue receiving raw bytes.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from flask import Response, jsonify, redirect, request

from utils.log_sanitize import sanitize_log_value

from .client import generate_presigned_url
from .resolver import effective_object, resolve_read_config

logger = logging.getLogger(__name__)

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def _sanitize_disposition_filename(filename: str | None) -> str:
    clean = _SAFE_FILENAME_RE.sub("_", (filename or "").strip())
    return clean[:120] or "file"


def _requested_media_delivery() -> str:
    """Return the normalized ``X-Media-Delivery`` header, or ``""`` outside request context."""
    try:
        return (request.headers.get("X-Media-Delivery") or "").strip().lower()
    except RuntimeError:
        return ""


def should_force_local_delivery(*, mobile_opt_in: bool = False) -> bool:
    """Return True when the current HTTP request should bypass cloud presigned delivery."""
    try:
        if (request.args.get("source") or "").strip().lower() == "local":
            return True
        if mobile_opt_in:
            return _requested_media_delivery() not in {"redirect", "url"}
    except RuntimeError:
        # Outside Flask request context
        return mobile_opt_in
    return False


def try_presigned_redirect(
    db,
    row: Any,
    *,
    variant: str = "original",
    exact_original: bool = False,
    force_local: bool | None = None,
    mobile_opt_in: bool = False,
    content_type: str | None = None,
    inline_filename: str | None = None,
    expires_in: int | None = None,
) -> Response | None:
    """Attempt to return a short-lived HTTP 307 presigned redirect for ``row``.

    Returns ``None`` when the caller should fall back to local disk serving (for
    example: not synced yet, INV-2 pending edit sync, ``?source=local``, mobile
    client without opt-in header, unreadable config, or signing error).
    """
    if row is None:
        return None
    if force_local is True:
        return None
    if force_local is None and should_force_local_delivery(mobile_opt_in=mobile_opt_in):
        return None

    eff = effective_object(row, variant=variant, exact_original=exact_original)
    if not eff.can_use_cloud:
        return None

    s3_config = resolve_read_config(db, eff.s3_config_id)
    if s3_config is None:
        return None

    ttl = expires_in
    if ttl is None:
        ttl = 120 if variant in ("thumbnail", "edited_thumbnail") else 600

    extra_kwargs: dict[str, Any] = {}
    if content_type:
        extra_kwargs["response_content_type"] = content_type
    if inline_filename:
        safe_name = _sanitize_disposition_filename(inline_filename)
        extra_kwargs["response_content_disposition"] = f'inline; filename="{safe_name}"'

    try:
        url = generate_presigned_url(
            s3_config,
            object_key=eff.object_key,
            expires_in=ttl,
            **extra_kwargs,
        )
    except Exception as exc:  # noqa: BLE001 - graceful local fallback is intentional
        logger.warning(
            "OBJECT_STORAGE_PRESIGN_FALLBACK row_id=%s variant=%s error=%s",
            sanitize_log_value(getattr(row, "id", None)),
            sanitize_log_value(variant),
            sanitize_log_value(exc),
        )
        return None

    delivery_mode = _requested_media_delivery()
    if delivery_mode == "url":
        resp = jsonify({"url": url})
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["X-Media-Source"] = "cloud"
        resp.headers["X-Media-Delivery"] = "url"
        resp.headers["Vary"] = "Authorization, X-Media-Delivery"
        if variant in ("thumbnail", "edited_thumbnail"):
            resp.headers["X-Thumbnail"] = "true"
        return resp

    resp = redirect(url, code=307)
    # Revalidate auth at Flask on every navigation while letting browser cache the
    # bucketed immutable cloud URL (Cache-Control: private, max-age=300 on object).
    resp.headers["Cache-Control"] = "private, no-cache"
    resp.headers["X-Media-Source"] = "cloud"
    if variant in ("thumbnail", "edited_thumbnail"):
        resp.headers["X-Thumbnail"] = "true"
    if mobile_opt_in:
        resp.headers["Vary"] = "Authorization, X-Media-Delivery"
    return resp
