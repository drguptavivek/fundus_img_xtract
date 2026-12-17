"""Versioned credential encryption for cloud object storage (v2 HKDF + NaCl SecretBox).

Design:
- Master key comes from ``S3_ENCRYPTION_KEY`` (32-byte base64, never stored in DB).
- Optional ``S3_ENCRYPTION_KEY_ID`` (default ``"k1"``) identifies the active master key.
- Optional ``S3_ENCRYPTION_PREVIOUS_KEYS`` (comma-separated ``kid:base64key`` pairs)
  allows zero-downtime decryption during master-key rotation.
- ``v2:<kid>:<base64(salt_16B || SecretBox(derived_key).encrypt(plaintext))>``:
  - Per-secret 16-byte random salt.
  - ``derived_key = HKDF-SHA256(ikm=master_key, salt=salt_16B, info=b"fundus-obj-v2|" + purpose)``
  - Purpose binding (``access_key``, ``secret_key``, ``url_signing_pepper``) prevents
    swapping ciphertexts across credential fields.
  - Fast microsecond derivation (eliminates per-request 64 MiB Argon2id overhead).
- Backward-compatible ``v1:`` decryption is preserved for legacy hospital-keyed ciphertexts.
"""
from __future__ import annotations

import base64
import os
import secrets
from typing import Final

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from nacl.encoding import Base64Encoder
from nacl.exceptions import CryptoError
from nacl.secret import SecretBox

from .exceptions import StorageEncryptionError

VALID_PURPOSES: Final[frozenset[str]] = frozenset(
    {
        "access_key",
        "secret_key",
        "url_signing_pepper",
        "generic",
    }
)
DEFAULT_KEY_ID: Final[str] = "k1"
_SALT_LENGTH: Final[int] = 16
_MASTER_KEY_LENGTH: Final[int] = 32
_INFO_PREFIX: Final[bytes] = b"fundus-obj-v2|"


def _decode_master_key(raw: str, *, env_name: str) -> bytes:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise StorageEncryptionError(f"{env_name} is not configured.")
    try:
        key = base64.b64decode(cleaned.encode("ascii"), validate=True)
    except Exception as exc:
        raise StorageEncryptionError(f"Invalid base64 in {env_name}.") from exc
    if len(key) != _MASTER_KEY_LENGTH:
        raise StorageEncryptionError(f"{env_name} must decode to exactly 32 bytes (got {len(key)}).")
    return key


def get_active_master_key() -> tuple[str, bytes]:
    """Return ``(key_id, 32-byte master_key)`` for new v2 encryptions."""
    raw = os.getenv("S3_ENCRYPTION_KEY")
    if not raw:
        raise StorageEncryptionError(
            "S3_ENCRYPTION_KEY not set in environment. Generate with: "
            "python -c 'import os, base64; print(base64.b64encode(os.urandom(32)).decode())'"
        )
    key_id = (os.getenv("S3_ENCRYPTION_KEY_ID") or DEFAULT_KEY_ID).strip()
    if not key_id or ":" in key_id or len(key_id) > 32:
        raise StorageEncryptionError("S3_ENCRYPTION_KEY_ID must be 1-32 chars and must not contain ':'.")
    return key_id, _decode_master_key(raw, env_name="S3_ENCRYPTION_KEY")


def _load_key_ring() -> dict[str, bytes]:
    """Load active master key plus optional previous keys for decryption."""
    active_kid, active_key = get_active_master_key()
    ring: dict[str, bytes] = {active_kid: active_key}
    raw_previous = (os.getenv("S3_ENCRYPTION_PREVIOUS_KEYS") or "").strip()
    if raw_previous:
        for entry in raw_previous.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" not in entry:
                raise StorageEncryptionError(
                    "S3_ENCRYPTION_PREVIOUS_KEYS entries must use 'kid:base64key' format."
                )
            kid, b64_key = entry.split(":", 1)
            kid = kid.strip()
            if not kid:
                raise StorageEncryptionError("Empty key id in S3_ENCRYPTION_PREVIOUS_KEYS.")
            if kid not in ring:
                ring[kid] = _decode_master_key(b64_key, env_name=f"S3_ENCRYPTION_PREVIOUS_KEYS[{kid}]")
    return ring


def _validate_purpose(purpose: str) -> bytes:
    if purpose not in VALID_PURPOSES:
        raise StorageEncryptionError(f"Unsupported encryption purpose: {purpose!r}")
    return _INFO_PREFIX + purpose.encode("ascii")


def _derive_v2_key(master_key: bytes, salt: bytes, purpose: str) -> bytes:
    info = _validate_purpose(purpose)
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=info,
    )
    return hkdf.derive(master_key)


def is_v2_ciphertext(ciphertext: str | None) -> bool:
    return bool(ciphertext and ciphertext.startswith("v2:"))


def inspect_ciphertext_version(ciphertext: str | None) -> str:
    """Return a safe, non-secret version label such as ``'v2:k1'``, ``'v1'``, or ``'none'``."""
    if not ciphertext:
        return "none"
    if ciphertext.startswith("v2:"):
        parts = ciphertext.split(":", 2)
        if len(parts) == 3 and parts[1]:
            return f"v2:{parts[1]}"
        return "v2:malformed"
    if ciphertext.startswith("v1:"):
        return "v1"
    return "unknown"


def get_loaded_key_ids() -> tuple[str, tuple[str, ...]]:
    """Return ``(active_key_id, previous_key_ids)`` currently loaded from environment."""
    active_kid, _ = get_active_master_key()
    ring = _load_key_ring()
    previous = tuple(sorted(k for k in ring if k != active_kid))
    return active_kid, previous


def encrypt_storage_secret(plaintext: str, *, purpose: str = "generic", key_id: str | None = None) -> str:
    """Encrypt a storage credential or pepper into ``v2:<kid>:<b64>`` format."""
    if not isinstance(plaintext, str) or not plaintext:
        raise StorageEncryptionError("Plaintext secret must be a non-empty string.")
    active_kid, active_key = get_active_master_key()
    if key_id is not None and key_id != active_kid:
        ring = _load_key_ring()
        if key_id not in ring:
            raise StorageEncryptionError(f"Unknown encryption key id: {key_id!r}")
        chosen_kid, chosen_key = key_id, ring[key_id]
    else:
        chosen_kid, chosen_key = active_kid, active_key

    salt = secrets.token_bytes(_SALT_LENGTH)
    derived = _derive_v2_key(chosen_key, salt, purpose)
    box = SecretBox(derived)
    encrypted = box.encrypt(plaintext.encode("utf-8"))
    payload = base64.b64encode(salt + bytes(encrypted)).decode("ascii")
    return f"v2:{chosen_kid}:{payload}"


def decrypt_storage_secret(
    ciphertext: str,
    *,
    purpose: str = "generic",
    legacy_hospital_id: int | None = None,
) -> str:
    """Decrypt a ``v2:<kid>:<b64>`` (or legacy ``v1:<b64>``) storage secret."""
    if not isinstance(ciphertext, str) or not ciphertext:
        raise StorageEncryptionError("Ciphertext must be a non-empty string.")

    if ciphertext.startswith("v2:"):
        parts = ciphertext.split(":", 2)
        if len(parts) != 3 or not parts[1] or not parts[2]:
            raise StorageEncryptionError("Malformed v2 ciphertext envelope.")
        _, kid, b64_payload = parts
        ring = _load_key_ring()
        master_key = ring.get(kid)
        if master_key is None:
            raise StorageEncryptionError(f"Encryption key id {kid!r} is not present in master key ring.")
        try:
            raw = base64.b64decode(b64_payload.encode("ascii"), validate=True)
        except Exception as exc:
            raise StorageEncryptionError("Invalid base64 payload in v2 ciphertext.") from exc
        if len(raw) <= _SALT_LENGTH + SecretBox.NONCE_SIZE:
            raise StorageEncryptionError("Truncated v2 ciphertext payload.")
        salt = raw[:_SALT_LENGTH]
        boxed = raw[_SALT_LENGTH:]
        derived = _derive_v2_key(master_key, salt, purpose)
        try:
            plaintext = SecretBox(derived).decrypt(boxed)
        except CryptoError as exc:
            raise StorageEncryptionError("Decryption failed (wrong key, wrong purpose, or tampered data).") from exc
        return plaintext.decode("utf-8")

    if ciphertext.startswith("v1:"):
        if legacy_hospital_id is None:
            raise StorageEncryptionError("Legacy v1 ciphertext requires legacy_hospital_id for decryption.")
        from utils.s3_encryption_nacl import decrypt_secret as legacy_decrypt_v1

        try:
            return legacy_decrypt_v1(ciphertext, legacy_hospital_id)
        except Exception as exc:
            raise StorageEncryptionError(f"Legacy v1 decryption failed: {exc}") from exc

    raise StorageEncryptionError("Unsupported ciphertext version prefix (expected 'v2:' or 'v1:').")


def generate_signing_pepper() -> str:
    """Generate a cryptographically random 32-byte URL signing pepper (base64)."""
    return Base64Encoder.encode(secrets.token_bytes(32)).decode("ascii")
