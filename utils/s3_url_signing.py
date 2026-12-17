"""
S3 URL Signing using HMAC for Hospital Isolation

Provides secure media access tokens that prevent cross-hospital access
through hospital-specific HMAC signing keys (peppers).

Token Format:
    /media/{uuid}?token=HMAC&expires=timestamp

Where:
    HMAC = SHA256(uuid + expires + hospital_pepper)
    expires = Unix timestamp when token expires

Security Flow:
1. Token expires in 5 minutes (short-lived)
2. Pepper rotation with 24hr grace period
3. Hospital-specific pepper prevents cross-hospital access
4. Pepper is encrypted with hospital-derived key

Environment Variables:
    S3_ENCRYPTION_KEY: Master encryption key (for pepper encryption)

Example:
    >>> from utils.s3_url_signing import generate_media_token, validate_media_token
    >>> token, expires = generate_media_token("abc-123", hospital_id=1, expires_in=300)
    >>> validate_media_token("abc-123", token, expires, hospital_id=1)
    True
"""

import hmac
import hashlib
import secrets
import logging
from datetime import datetime, timedelta, timezone
from typing import Literal

from db_transaction_manager import get_db_session
from auth.utils import utcnow
from object_storage.encryption import decrypt_storage_secret
from object_storage.key_rotation import rotate_signing_pepper
from object_storage.resolver import get_default_global_config
from utils.log_sanitize import sanitize_log_value

logger = logging.getLogger('security.s3_url_signing')
audit_logger = logging.getLogger('security.audit')


# Token configuration
DEFAULT_EXPIRES_IN = 300  # 5 minutes in seconds
MIN_EXPIRES_IN = 60     # 1 minute minimum
MAX_EXPIRES_IN = 3600    # 1 hour maximum
GRACE_PERIOD_HOURS = 24  # Pepper rotation grace period


def _resolve_signing_config(db, hospital_id: int | None):
    """Resolve active signing config for legacy hospital_id, falling back to Default Global."""
    from models import S3Config

    if hospital_id is not None:
        cfg = db.query(S3Config).filter_by(hospital_id=hospital_id, is_active=True).first()
        if cfg is not None:
            return cfg
    return get_default_global_config(db)


def generate_media_token(
    file_uuid: str,
    hospital_id: int,
    expires_in: int = DEFAULT_EXPIRES_IN
) -> tuple[str, int]:
    """
    Generate HMAC-signed media access token for a file.

    The token is hospital-specific using the hospital's URL signing pepper,
    preventing cross-hospital access even if URLs are shared.

    Args:
        file_uuid: File UUID to generate token for
        hospital_id: Hospital ID (to get pepper from active S3 config)
        expires_in: Token validity in seconds (default: 5 min, range: 60-3600)

    Returns:
        (token, expires_timestamp) tuple where:
        - token: Hex-encoded HMAC-SHA256 hash
        - expires_timestamp: Unix timestamp when token expires

    Raises:
        ValueError: If hospital has no active S3 config
        ValueError: If expires_in is out of valid range

    Example:
        >>> token, expires = generate_media_token("abc-123-def", hospital_id=1)
        >>> # Media URL: /media/abc-123-def?token=7a8f3b...&expires=1735200000
    """
    # Validate expires_in range
    if not MIN_EXPIRES_IN <= expires_in <= MAX_EXPIRES_IN:
        raise ValueError(
            f"expires_in must be between {MIN_EXPIRES_IN} and {MAX_EXPIRES_IN} seconds, "
            f"got {expires_in}"
        )

    # Get active S3 config (legacy hospital or Default Global)
    with get_db_session() as db:
        s3_config = _resolve_signing_config(db, hospital_id)

        if not s3_config:
            raise ValueError(f"No active S3 config for hospital {hospital_id}")

        # Decrypt pepper (supports both v2:<kid>: and legacy v1:)
        pepper = decrypt_storage_secret(
            s3_config.url_signing_pepper,
            purpose="url_signing_pepper",
            legacy_hospital_id=s3_config.hospital_id,
        )

        # Generate token
        expires = int(datetime.now(tz=timezone.utc).timestamp()) + expires_in
        message = f"{file_uuid}:{expires}"
        token = hmac.new(
            pepper.encode(),
            message.encode(),
            hashlib.sha256
        ).hexdigest()

        audit_logger.info(
            "S3_TOKEN_GENERATED | uuid=%s | hospital_id=%s | expires_in=%s | expires=%s",
            sanitize_log_value(file_uuid),
            hospital_id,
            expires_in,
            expires
        )

        return token, expires


def validate_media_token(
    file_uuid: str,
    token: str,
    expires: int,
    hospital_id: int
) -> bool:
    """
    Validate HMAC token (checks current + previous pepper for rotation).

    Security checks:
    1. Token not expired (expires timestamp > current time)
    2. HMAC signature valid with current pepper
    3. If recently rotated, also check with previous pepper (24hr grace)

    Args:
        file_uuid: File UUID from URL
        token: HMAC token from URL query parameter
        expires: Expiry timestamp from URL query parameter
        hospital_id: Hospital ID (to get pepper from active S3 config)

    Returns:
        True if token is valid, False otherwise

    Example:
        >>> token, expires = generate_media_token("abc-123", hospital_id=1)
        >>> validate_media_token("abc-123", token, expires, hospital_id=1)
        True

        >>> # Different hospital cannot validate
        >>> validate_media_token("abc-123", token, expires, hospital_id=2)
        False
    """
    # Check expiration first (cheap check)
    if datetime.now(tz=timezone.utc).timestamp() > expires:
        audit_logger.warning(
            "S3_TOKEN_EXPIRED | uuid=%s | hospital_id=%s | expires=%s | token=%s",
            sanitize_log_value(file_uuid),
            hospital_id,
            expires,
            sanitize_log_value(token[:16]) + "..."
        )
        return False

    # Get active S3 config (legacy hospital or Default Global)
    with get_db_session() as db:
        s3_config = _resolve_signing_config(db, hospital_id)

        if not s3_config:
            audit_logger.error(
                "S3_TOKEN_VALIDATE_NO_CONFIG | uuid=%s | hospital_id=%s | token=%s",
                sanitize_log_value(file_uuid),
                hospital_id,
                sanitize_log_value(token[:16]) + "..."
            )
            return False

        # Decrypt current pepper
        try:
            current_pepper = decrypt_storage_secret(
                s3_config.url_signing_pepper,
                purpose="url_signing_pepper",
                legacy_hospital_id=s3_config.hospital_id,
            )
        except Exception as e:
            audit_logger.error(
                "S3_TOKEN_DECRYPT_PEPPER_FAILED | uuid=%s | hospital_id=%s | error=%s",
                sanitize_log_value(file_uuid),
                hospital_id,
                sanitize_log_value(str(e))
            )
            return False

        # Validate with current pepper
        message = f"{file_uuid}:{expires}"
        expected = hmac.new(
            current_pepper.encode(),
            message.encode(),
            hashlib.sha256
        ).hexdigest()

        # Constant-time comparison (prevents timing attacks)
        if hmac.compare_digest(token, expected):
            audit_logger.info(
                "S3_TOKEN_VALID | uuid=%s | hospital_id=%s | expires=%s",
                sanitize_log_value(file_uuid),
                hospital_id,
                expires
            )
            return True

        # If rotated recently, check previous pepper (24hr grace period)
        if s3_config.pepper_rotated_at and s3_config.url_signing_pepper_previous:
            grace_period = timedelta(hours=GRACE_PERIOD_HOURS)

            # Check if we're still within grace period
            if utcnow() - s3_config.pepper_rotated_at < grace_period:
                try:
                    previous_pepper = decrypt_storage_secret(
                        s3_config.url_signing_pepper_previous,
                        purpose="url_signing_pepper",
                        legacy_hospital_id=s3_config.hospital_id,
                    )
                    expected_prev = hmac.new(
                        previous_pepper.encode(),
                        message.encode(),
                        hashlib.sha256
                    ).hexdigest()

                    if hmac.compare_digest(token, expected_prev):
                        audit_logger.info(
                            "S3_TOKEN_VALID_GRACE | uuid=%s | hospital_id=%s | "
                            "validated_with_previous_pepper | rotated_at=%s",
                            sanitize_log_value(file_uuid),
                            hospital_id,
                            s3_config.pepper_rotated_at
                        )
                        return True
                except Exception as e:
                    logger.error(
                        f"Failed to validate with previous pepper for hospital {hospital_id}: {e}"
                    )

        # Token invalid
        audit_logger.warning(
            "S3_TOKEN_INVALID | uuid=%s | hospital_id=%s | token=%s | expires=%s | "
            "possible_reason=cross_hospital_or_wrong_pepper",
            sanitize_log_value(file_uuid),
            hospital_id,
            sanitize_log_value(token[:16]) + "...",
            expires
        )
        return False


def rotate_pepper(s3_config_id: int, auto: bool = False) -> dict:
    """Rotate URL signing pepper for an S3 config (delegates to ``object_storage.key_rotation``)."""
    from db_transaction_manager import transaction_scope
    from models import S3Config
    from object_storage.exceptions import StorageNotFoundError

    with transaction_scope() as db:
        cfg = db.get(S3Config, s3_config_id)
        if cfg is None:
            raise ValueError(f"S3 config {s3_config_id} not found")
        if not cfg.url_signing_pepper:
            raise ValueError(f"S3 config {s3_config_id} has no pepper to rotate")
        try:
            result = rotate_signing_pepper(db, s3_config_id, auto=auto)
        except StorageNotFoundError as exc:
            raise ValueError(str(exc)) from exc
        previous_encrypted = cfg.url_signing_pepper_previous
        return {
            "s3_config_id": result.s3_config_id,
            "scope": result.scope,
            "project_id": result.project_id,
            "hospital_id": result.hospital_id,
            "previous_pepper_encrypted": previous_encrypted,
            "pepper_rotated_at": result.pepper_rotated_at.isoformat(),
        }


def generate_media_url(
    file_uuid: str,
    hospital_id: int,
    variant: str = "orig"
) -> str:
    """
    Generate complete media URL with HMAC token for file access.

    Args:
        file_uuid: File UUID
        hospital_id: Hospital ID
        variant: File variant - "orig" or "edited"

    Returns:
        Complete media URL with token and expires parameters

    Example:
        >>> url = generate_media_url("abc-123-def", hospital_id=1)
        >>> # Returns: /media/abc-123-def?token=7a8f3b...&expires=1735200000
    """
    token, expires = generate_media_token(file_uuid, hospital_id)

    if variant == "edited":
        return f"/media/{file_uuid}/edited?token={token}&expires={expires}"
    else:
        return f"/media/{file_uuid}?token={token}&expires={expires}"


def auto_rotate_peppers() -> dict:
    """
    Run pepper auto-rotation for configs with auto_rotate_pepper=True.

    This function is designed to be called by Celery Beat on an hourly schedule.
    It checks each config's rotation_time in rotation_timezone and rotates
    the pepper if past the scheduled time.

    Celery Beat Schedule:
        from celery.schedules import crontab

        app.conf.beat_schedule = {
            'auto-rotate-peppers': {
                'task': 'utils.s3_url_signing.auto_rotate_peppers',
                'schedule': crontab(minute=0),  # Every hour
            },
        }

    Returns:
        Dictionary with rotation statistics:
        - checked: Number of configs with auto-rotation enabled
        - rotated: Number of configs rotated
        - failed: List of (config_id, error_message) tuples

    Example:
        >>> stats = auto_rotate_peppers()
        >>> print(f"Rotated {stats['rotated']}/{stats['checked']} configs"
    """
    from models import S3Config
    import pytz
    from auth.utils import utcnow

    with get_db_session() as db:
        # Get all non-archived configs with auto-rotation enabled
        configs = db.query(S3Config).filter_by(auto_rotate_pepper=True, is_archived=False).all()

        rotated_count = 0
        failed = []

        for config in configs:
            if should_rotate_now(config):
                try:
                    rotate_pepper(config.id, auto=True)

                    # Update last run timestamp
                    config.rotation_last_run = utcnow()
                    db.commit()

                    rotated_count += 1

                except Exception as e:
                    logger.error(
                        f"Failed to auto-rotate pepper for config {config.id}: {e}"
                    )
                    failed.append((config.id, str(e)))

        logger.info(
            f"Auto-rotation complete: {rotated_count}/{len(configs)} configs rotated"
        )

        return {
            "checked": len(configs),
            "rotated": rotated_count,
            "failed": failed,
        }


def should_rotate_now(s3_config) -> bool:
    """
    Check if pepper should be rotated now based on local_admin's timezone.

    Args:
        s3_config: S3Config with auto_rotate_pepper=True

    Returns:
        True if it's time to rotate (haven't rotated today at specified time)

    Rotation Logic:
    - Check current time in config's rotation_timezone
    - Compare with config's rotation_time (e.g., "02:00:00")
    - If past rotation time today and not yet rotated today → rotate
    """
    import pytz

    if not s3_config.rotation_time or not s3_config.rotation_timezone:
        return False

    try:
        tz = pytz.timezone(s3_config.rotation_timezone)
    except pytz.UnknownTimeZoneError:
        logger.error(
            f"Invalid timezone for config {s3_config.id}: "
            f"{s3_config.rotation_timezone}"
        )
        return False

    now_local = datetime.now(tz)
    rotation_datetime_today = datetime.combine(
        now_local.date(),
        s3_config.rotation_time,
        tzinfo=tz
    )

    # Already rotated today?
    if s3_config.rotation_last_run:
        last_run_local = s3_config.rotation_last_run.astimezone(tz)
        if last_run_local.date() == now_local.date():
            return False  # Already rotated today

    # Is it past rotation time?
    return now_local >= rotation_datetime_today


# ============================================================================
# Media URL Helpers (for use in templates and views)
# ============================================================================

def get_media_url_params(file_uuid: str, hospital_id: int) -> dict:
    """
    Get token and expires parameters for media URL.

    Convenience function for use in templates and views.

    Args:
        file_uuid: File UUID
        hospital_id: Hospital ID

    Returns:
        Dictionary with 'token' and 'expires' keys

    Example:
        >>> params = get_media_url_params("abc-123", hospital_id=1)
        >>> url = f"/media/abc-123?token={params['token']}&expires={params['expires']}"
    """
    token, expires = generate_media_token(file_uuid, hospital_id)
    return {"token": token, "expires": expires}


def is_token_expired(expires: int) -> bool:
    """
    Check if a media token has expired.

    Args:
        expires: Expiry timestamp from URL

    Returns:
        True if expired, False otherwise

    Example:
        >>> is_token_expired(1735200000)  # Past timestamp
        True
        >>> is_token_expired(9999999999)  # Future timestamp
        False
    """
    return datetime.now(tz=timezone.utc).timestamp() > expires
