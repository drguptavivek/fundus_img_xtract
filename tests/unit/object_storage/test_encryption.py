"""Unit tests for object_storage.encryption (v2:<kid> HKDF + SecretBox & v1 compat)."""
from __future__ import annotations

import base64
import os

import pytest

from object_storage.encryption import (
    decrypt_storage_secret,
    encrypt_storage_secret,
    generate_signing_pepper,
    is_v2_ciphertext,
)
from object_storage.exceptions import StorageEncryptionError


def _random_b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


@pytest.fixture(autouse=True)
def _master_key(monkeypatch):
    monkeypatch.setenv("S3_ENCRYPTION_KEY", _random_b64_key())
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k1")
    monkeypatch.delenv("S3_ENCRYPTION_PREVIOUS_KEYS", raising=False)


def test_v2_round_trip_and_random_salts():
    ct1 = encrypt_storage_secret("GOOG1E_ACCESS_KEY", purpose="access_key")
    ct2 = encrypt_storage_secret("GOOG1E_ACCESS_KEY", purpose="access_key")
    assert is_v2_ciphertext(ct1)
    assert ct1.startswith("v2:k1:")
    assert ct1 != ct2  # unique salt + nonce
    assert decrypt_storage_secret(ct1, purpose="access_key") == "GOOG1E_ACCESS_KEY"
    assert decrypt_storage_secret(ct2, purpose="access_key") == "GOOG1E_ACCESS_KEY"


def test_v2_purpose_binding_prevents_field_swapping():
    ct = encrypt_storage_secret("super-secret-value", purpose="access_key")
    with pytest.raises(StorageEncryptionError, match="Decryption failed"):
        decrypt_storage_secret(ct, purpose="secret_key")
    with pytest.raises(StorageEncryptionError, match="Decryption failed"):
        decrypt_storage_secret(ct, purpose="url_signing_pepper")


def test_v2_master_key_rotation_with_previous_keys(monkeypatch):
    k1 = _random_b64_key()
    k2 = _random_b64_key()
    monkeypatch.setenv("S3_ENCRYPTION_KEY", k1)
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k1")
    old_ct = encrypt_storage_secret("rotated-secret", purpose="secret_key")

    # Rotate active key to k2 while keeping k1 in previous keys
    monkeypatch.setenv("S3_ENCRYPTION_KEY", k2)
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k2")
    monkeypatch.setenv("S3_ENCRYPTION_PREVIOUS_KEYS", f"k1:{k1}")

    new_ct = encrypt_storage_secret("rotated-secret", purpose="secret_key")
    assert new_ct.startswith("v2:k2:")
    assert decrypt_storage_secret(old_ct, purpose="secret_key") == "rotated-secret"
    assert decrypt_storage_secret(new_ct, purpose="secret_key") == "rotated-secret"


def test_v1_legacy_ciphertext_remains_decryptable():
    from utils.s3_encryption_nacl import clear_key_cache, encrypt_secret

    clear_key_cache()
    v1_ct = encrypt_secret("legacy-hospital-secret", hospital_id=42)
    assert v1_ct.startswith("v1:")
    assert not is_v2_ciphertext(v1_ct)
    assert decrypt_storage_secret(v1_ct, purpose="secret_key", legacy_hospital_id=42) == "legacy-hospital-secret"
    with pytest.raises(StorageEncryptionError, match="requires legacy_hospital_id"):
        decrypt_storage_secret(v1_ct, purpose="secret_key")


def test_invalid_key_and_tampered_ciphertext_fail_closed(monkeypatch):
    ct = encrypt_storage_secret("value", purpose="generic")
    tampered = ct[:-4] + ("AAAA" if ct[-4:] != "AAAA" else "BBBB")
    with pytest.raises(StorageEncryptionError):
        decrypt_storage_secret(tampered, purpose="generic")

    monkeypatch.setenv("S3_ENCRYPTION_KEY", base64.b64encode(b"short").decode("ascii"))
    with pytest.raises(StorageEncryptionError, match="exactly 32 bytes"):
        encrypt_storage_secret("value", purpose="generic")


def test_generate_signing_pepper_is_random_base64():
    p1 = generate_signing_pepper()
    p2 = generate_signing_pepper()
    assert p1 != p2
    assert len(base64.b64decode(p1)) == 32
