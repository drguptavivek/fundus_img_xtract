"""Bounded, credential-redacted HTTP evidence for the DR/DME provider."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from uuid import uuid4

import requests

from utils.log_sanitize import sanitize_log_value

logger = logging.getLogger("wai")
LIMIT = 32768
_URL = re.compile(r"https?://[^\s<>\"']+")
_PRIVATE = {"authorization", "proxy-authorization", "cookie", "set-cookie", "patient", "patient_id", "patient_name", "name", "phone", "email", "address", "dob", "date_of_birth", "original_filename", "token", "access_token", "api_key", "sig", "signature", "x-ms-copy-source", "x-amz-security-token", "password", "secret"}


class HTTPTrace:
    def __init__(self, token: str):
        self.trace_id = str(uuid4())
        self.request_id = None
        self.secrets = {token} if token else set()
        self.counts = {}

    def clean(self, value):
        if isinstance(value, dict):
            return {str(k): "[REDACTED]" if str(k).lower() in _PRIVATE else self.clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.clean(v) for v in value]
        if isinstance(value, str):
            for secret in sorted(self.secrets, key=len, reverse=True):
                value = value.replace(secret, "[REDACTED]")
            # Signed URL query strings are credentials, including in XML/HTML errors.
            return _URL.sub(lambda m: m.group(0).split("?", 1)[0] + ("?[REDACTED]" if "?" in m.group(0) else ""), value)
        return value

    def emit(self, event):
        event = self.clean({"trace_id": self.trace_id, "request_id": self.request_id, **event})
        # Bound bodies individually, preserving valid JSON and correlation fields.
        for key in ("body", "error"):
            if key in event:
                rendered = json.dumps(event[key], ensure_ascii=True, default=str)
                if len(rendered) > LIMIT:
                    event[key] = {"truncated": True, "original_characters": len(rendered), "preview": rendered[:LIMIT]}
        encoded = json.dumps(event, ensure_ascii=True, default=str)
        logger.info("madhunetrai_http %s", sanitize_log_value(encoded, max_len=len(encoded)))

    def request(self, session, method, url, *, stage, **kwargs):
        payload = kwargs.get("json") or {}
        if payload.get("request_id"):
            self.request_id = payload["request_id"]
        # Mask patient values even if the provider echoes them in free-form errors.
        def remember(value):
            if isinstance(value, dict):
                for v in value.values(): remember(v)
            elif isinstance(value, (list, tuple)):
                for v in value: remember(v)
            elif isinstance(value, str) and value:
                self.secrets.add(value)
        remember(payload.get("patient", {}))
        for image in payload.get("images", []):
            remember(image.get("original_filename"))
        self.counts[stage] = self.counts.get(stage, 0) + 1
        common = {"stage": stage, "attempt": self.counts[stage], "method": method, "url": url}
        data = kwargs.get("data")
        request_body = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()} if isinstance(data, bytes) else payload
        self.emit({**common, "event": "request", "headers": kwargs.get("headers", {}), "body": request_body, "timeout_seconds": kwargs.get("timeout")})
        started = time.monotonic()
        try:
            response = getattr(session, method.lower())(url, **kwargs)
        except requests.RequestException as exc:
            self.emit({**common, "event": "transport_error", "elapsed_ms": round((time.monotonic()-started)*1000, 2), "exception_type": type(exc).__name__, "error": str(exc)})
            raise
        try:
            body = response.json()
        except (ValueError, AttributeError):
            body = getattr(response, "text", "")
        self.emit({**common, "event": "response", "elapsed_ms": round((time.monotonic()-started)*1000, 2), "http_status": response.status_code, "headers": dict(getattr(response, "headers", {})), "body": body})
        return response
