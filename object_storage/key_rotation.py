"""Zero-downtime key rotation services for cloud object storage.

Handles:
1. **Master encryption key rotation** (`S3_ENCRYPTION_KEY` / `S3_ENCRYPTION_KEY_ID` +
   `S3_ENCRYPTION_PREVIOUS_KEYS`): inspects every encrypted column on `S3Config`,
   decrypts using the loaded keyring (including legacy `v1:` hospital-keyed rows),
   re-encrypts under the active `v2:<active_kid>:` key with field-specific HKDF
   purpose binding, verifies round-trip decryption before commit, and invalidates
   cached boto3 clients.
2. **URL signing pepper rotation** (`rotate_signing_pepper`): rotates per-config
   HMAC signing peppers using `v2:<active_kid>:` (works cleanly for global, project,
   and legacy hospital configs) while keeping the previous encrypted pepper valid
   for the 24-hour grace period.
"""
from __future__ import annotations

import logging
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from auth.utils import utcnow
from models import S3Config
from utils.log_sanitize import sanitize_log_value

from .client import invalidate_client_cache
from .dto import EncryptionKeyStatusDTO, MasterKeyRotationResultDTO, PepperRotationResultDTO
from .encryption import (
    decrypt_storage_secret,
    encrypt_storage_secret,
    generate_signing_pepper,
    get_active_master_key,
    get_loaded_key_ids,
    inspect_ciphertext_version,
)
from .exceptions import StorageConfigError, StorageEncryptionError, StorageNotFoundError

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("security.audit")

PEPPER_GRACE_PERIOD_HOURS: Final[int] = 24

_SECRET_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    ("access_key_encrypted", "access_key"),
    ("secret_key_encrypted", "secret_key"),
    ("url_signing_pepper", "url_signing_pepper"),
    ("url_signing_pepper_previous", "url_signing_pepper"),
)


def get_encryption_key_status(db: Session) -> EncryptionKeyStatusDTO:
    """Return a non-secret inventory of master keyring state and DB ciphertext versions."""
    active_kid, previous_kids = get_loaded_key_ids()
    target_version = f"v2:{active_kid}"

    configs = db.execute(select(S3Config).order_by(S3Config.id.asc())).scalars().all()
    counts: dict[str, int] = {}
    total_secrets = 0
    needs_reencryption = 0

    for cfg in configs:
        for attr, _purpose in _SECRET_FIELDS:
            raw = getattr(cfg, attr, None)
            if not raw:
                continue
            total_secrets += 1
            ver = inspect_ciphertext_version(raw)
            counts[ver] = counts.get(ver, 0) + 1
            if ver != target_version:
                needs_reencryption += 1

    return EncryptionKeyStatusDTO(
        active_key_id=active_kid,
        previous_key_ids=previous_kids,
        total_configs=len(configs),
        total_secrets=total_secrets,
        secrets_by_version=dict(sorted(counts.items())),
        needs_reencryption_count=needs_reencryption,
    )


def rotate_master_key_secrets(
    db: Session,
    *,
    dry_run: bool = False,
    actor_user_id: int | None = None,
) -> MasterKeyRotationResultDTO:
    """Re-encrypt all ``S3Config`` secrets not yet under the active ``v2:<kid>:`` master key.

    Zero-downtime procedure:
    1. Generate a new 32-byte base64 key and assign a new ``S3_ENCRYPTION_KEY_ID`` (e.g. ``k2``).
    2. Set ``S3_ENCRYPTION_KEY=<new_b64>``, ``S3_ENCRYPTION_KEY_ID=k2``, and
       ``S3_ENCRYPTION_PREVIOUS_KEYS=k1:<old_b64>`` in the environment.
    3. Restart app/workers so both ``k1`` (read) and ``k2`` (read/write) are loaded.
    4. Run ``rotate_master_key_secrets(db, dry_run=False)`` via
       ``make object-storage-rotate-master-key ARGS="--apply"``.
    5. Verify ``needs_reencryption_count == 0``, then remove ``k1`` from
       ``S3_ENCRYPTION_PREVIOUS_KEYS`` and restart.
    """
    active_kid, _ = get_active_master_key()
    target_version = f"v2:{active_kid}"

    configs = db.execute(select(S3Config).order_by(S3Config.id.asc())).scalars().all()
    configs_updated = 0
    secrets_reencrypted = 0
    secrets_already_current = 0

    for cfg in configs:
        cfg_changed = False
        legacy_hosp = getattr(cfg, "hospital_id", None)
        for attr, purpose in _SECRET_FIELDS:
            raw = getattr(cfg, attr, None)
            if not raw:
                continue
            ver = inspect_ciphertext_version(raw)
            if ver == target_version:
                secrets_already_current += 1
                continue

            # Decrypt with existing key (fails closed if previous key is missing)
            plaintext = decrypt_storage_secret(
                raw,
                purpose=purpose,
                legacy_hospital_id=legacy_hosp,
            )
            if not dry_run:
                new_ciphertext = encrypt_storage_secret(plaintext, purpose=purpose, key_id=active_kid)
                # Verify round-trip before assigning
                verified = decrypt_storage_secret(new_ciphertext, purpose=purpose)
                if verified != plaintext:
                    raise StorageEncryptionError(
                        f"Round-trip verification failed while re-encrypting S3Config id={cfg.id} field={attr}."
                    )
                setattr(cfg, attr, new_ciphertext)
            secrets_reencrypted += 1
            cfg_changed = True

        if cfg_changed:
            configs_updated += 1
            if not dry_run:
                cfg.updated_at = utcnow()

    if not dry_run and configs_updated > 0:
        db.flush()
        invalidate_client_cache()
        audit_logger.info(
            "OBJECT_STORAGE_MASTER_KEY_ROTATED active_kid=%s configs_updated=%d secrets_reencrypted=%d actor_user_id=%s",
            sanitize_log_value(active_kid),
            configs_updated,
            secrets_reencrypted,
            sanitize_log_value(actor_user_id),
        )

    return MasterKeyRotationResultDTO(
        active_key_id=active_kid,
        dry_run=dry_run,
        configs_scanned=len(configs),
        configs_updated=configs_updated,
        secrets_reencrypted=secrets_reencrypted,
        secrets_already_current=secrets_already_current,
    )


def rotate_signing_pepper(
    db: Session,
    config_id: int,
    *,
    actor_user_id: int | None = None,
    auto: bool = False,
) -> PepperRotationResultDTO:
    """Rotate one ``S3Config``'s HMAC URL-signing pepper under ``v2:<active_kid>:``.

    Preserves the prior encrypted pepper in ``url_signing_pepper_previous`` for the
    24-hour grace period so already-issued signed links do not break mid-session.
    """
    cfg = db.get(S3Config, config_id)
    if cfg is None:
        raise StorageNotFoundError(f"Storage configuration {config_id} not found.")
    if cfg.is_archived:
        raise StorageConfigError("Cannot rotate URL signing pepper on an archived storage configuration.")

    # Re-encrypt previous pepper under active v2 key if present and decryptable
    previous_encrypted = cfg.url_signing_pepper
    if previous_encrypted:
        prev_plain = decrypt_storage_secret(
            previous_encrypted,
            purpose="url_signing_pepper",
            legacy_hospital_id=getattr(cfg, "hospital_id", None),
        )
        previous_encrypted = encrypt_storage_secret(prev_plain, purpose="url_signing_pepper")

    new_pepper_plain = generate_signing_pepper()
    new_pepper_encrypted = encrypt_storage_secret(new_pepper_plain, purpose="url_signing_pepper")
    rotated_at = utcnow()

    cfg.url_signing_pepper_previous = previous_encrypted
    cfg.url_signing_pepper = new_pepper_encrypted
    cfg.pepper_rotated_at = rotated_at
    cfg.updated_at = rotated_at
    if auto:
        cfg.rotation_last_run = rotated_at
    db.flush()

    log_fn = logger.info if auto else audit_logger.info
    log_fn(
        "OBJECT_STORAGE_PEPPER_ROTATED config_id=%d scope=%s project_id=%s hospital_id=%s auto=%s actor_user_id=%s rotated_at=%s",
        cfg.id,
        sanitize_log_value(cfg.scope),
        sanitize_log_value(cfg.project_id),
        sanitize_log_value(cfg.hospital_id),
        auto,
        sanitize_log_value(actor_user_id),
        rotated_at.isoformat(),
    )

    return PepperRotationResultDTO(
        s3_config_id=cfg.id,
        scope=cfg.scope,
        project_id=cfg.project_id,
        hospital_id=cfg.hospital_id,
        pepper_rotated_at=rotated_at,
        grace_period_hours=PEPPER_GRACE_PERIOD_HOURS,
        auto=auto,
    )
