"""Integration tests for zero-downtime master key rotation, pepper rotation, and encryption status API."""
from __future__ import annotations

import base64
import os
from uuid import uuid4

import pytest

from models import Project, S3Config
from object_storage.encryption import decrypt_storage_secret, inspect_ciphertext_version
from object_storage.key_rotation import (
    get_encryption_key_status,
    rotate_master_key_secrets,
    rotate_signing_pepper,
)
from object_storage.service import create_storage_config
from tests.helpers.factories import UserFactory
from utils.s3_url_signing import generate_media_token, rotate_pepper, validate_media_token


def test_zero_downtime_master_key_rotation_k1_to_k2_and_status_api(
    app, db_session, core_test_data, monkeypatch
):
    key_k1 = base64.b64encode(os.urandom(32)).decode("ascii")
    key_k2 = base64.b64encode(os.urandom(32)).decode("ascii")

    monkeypatch.setenv("S3_ENCRYPTION_KEY", key_k1)
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k1")
    monkeypatch.delenv("S3_ENCRYPTION_PREVIOUS_KEYS", raising=False)

    admin = UserFactory.create_admin(db_session, username=f"admin_rot_{uuid4().hex[:8]}")
    client = app.test_client(user=admin)

    project = Project(title=f"Rot Proj {uuid4().hex[:6]}", code=f"RP{uuid4().hex[:6]}".upper())
    db_session.add(project)
    db_session.flush()

    g_cfg = create_storage_config(
        db_session,
        actor_user_id=admin.id,
        scope="global",
        name=f"Global Rot {uuid4().hex[:6]}",
        provider="gcp",
        bucket_name="rot-global-bkt",
        region="asia-south1",
        access_key="GOOG1E_ORIG_AK",
        secret_key="GOOG1E_ORIG_SK",
        set_default_global=True,
    )
    p_cfg = create_storage_config(
        db_session,
        actor_user_id=admin.id,
        scope="project",
        project_id=project.id,
        name=f"Proj Rot {uuid4().hex[:6]}",
        provider="r2",
        provider_account_id="acct1234",
        bucket_name="rot-proj-bkt",
        region="auto",
        access_key="R2_ORIG_AK",
        secret_key="R2_ORIG_SK",
    )

    # Rotate pepper once under k1 so url_signing_pepper_previous is also populated
    rotate_signing_pepper(db_session, g_cfg.id, actor_user_id=admin.id)

    # Initial status under k1 -> 0 secrets need re-encryption
    st1 = get_encryption_key_status(db_session)
    assert st1.active_key_id == "k1"
    assert st1.needs_reencryption_count == 0
    assert st1.secrets_by_version.get("v2:k1", 0) >= 7  # 4 on g_cfg + 3 on p_cfg

    # Switch env to k2 active + k1 in S3_ENCRYPTION_PREVIOUS_KEYS (zero-downtime overlap)
    monkeypatch.setenv("S3_ENCRYPTION_KEY", key_k2)
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k2")
    monkeypatch.setenv("S3_ENCRYPTION_PREVIOUS_KEYS", f"k1:{key_k1}")

    api_st = client.get("/api/object-storage/encryption/status")
    assert api_st.status_code == 200
    enc_json = api_st.get_json()["encryption"]
    assert enc_json["active_key_id"] == "k2"
    assert enc_json["previous_key_ids"] == ["k1"]
    assert enc_json["needs_reencryption_count"] >= 7

    # Dry-run counts secrets without modifying DB
    dry = rotate_master_key_secrets(db_session, dry_run=True, actor_user_id=admin.id)
    assert dry.dry_run is True
    assert dry.secrets_reencrypted >= 7
    row_g = db_session.get(S3Config, g_cfg.id)
    assert inspect_ciphertext_version(row_g.access_key_encrypted) == "v2:k1"

    # Apply re-encryption -> all secrets move to v2:k2
    applied = rotate_master_key_secrets(db_session, dry_run=False, actor_user_id=admin.id)
    assert applied.dry_run is False
    assert applied.secrets_reencrypted >= 7

    st2 = get_encryption_key_status(db_session)
    assert st2.needs_reencryption_count == 0
    assert "v2:k1" not in st2.secrets_by_version
    assert st2.secrets_by_version["v2:k2"] >= 7

    # Remove k1 completely from environment -> every secret still decrypts cleanly with k2 alone!
    monkeypatch.delenv("S3_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    db_session.refresh(row_g)
    row_p = db_session.get(S3Config, p_cfg.id)
    assert decrypt_storage_secret(row_g.access_key_encrypted, purpose="access_key") == "GOOG1E_ORIG_AK"
    assert decrypt_storage_secret(row_g.secret_key_encrypted, purpose="secret_key") == "GOOG1E_ORIG_SK"
    assert decrypt_storage_secret(row_p.access_key_encrypted, purpose="access_key") == "R2_ORIG_AK"
    assert decrypt_storage_secret(row_p.secret_key_encrypted, purpose="secret_key") == "R2_ORIG_SK"


def test_pepper_rotation_api_and_24h_grace_period_on_global_config(
    app, db_session, core_test_data, monkeypatch
):
    monkeypatch.setenv("S3_ENCRYPTION_KEY", base64.b64encode(os.urandom(32)).decode("ascii"))
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k1")
    monkeypatch.delenv("S3_ENCRYPTION_PREVIOUS_KEYS", raising=False)

    admin = UserFactory.create_admin(db_session, username=f"admin_pep_{uuid4().hex[:8]}")
    client = app.test_client(user=admin)
    hospital = db_session.merge(core_test_data["hospital"])

    g_cfg = create_storage_config(
        db_session,
        actor_user_id=admin.id,
        scope="global",
        name=f"Pepper Global {uuid4().hex[:6]}",
        provider="gcp",
        bucket_name="pep-global-bkt",
        region="asia-south1",
        access_key="AK",
        secret_key="SK",
        set_default_global=True,
    )
    assert db_session.get(S3Config, g_cfg.id).hospital_id is None

    # Issue a signed token before rotation (resolves Default Global even with no hospital-scoped config)
    file_uuid = str(uuid4())
    old_token, old_expires = generate_media_token(file_uuid, hospital_id=hospital.id, expires_in=300)
    assert validate_media_token(file_uuid, old_token, old_expires, hospital_id=hospital.id) is True

    # Rotate pepper via REST API on global config (hospital_id=None must NOT crash!)
    resp = client.post(f"/api/object-storage/configs/{g_cfg.id}/rotate-pepper", json={})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["rotation"]["grace_period_hours"] == 24

    # Both old token (grace period) AND new token validate cleanly
    assert validate_media_token(file_uuid, old_token, old_expires, hospital_id=hospital.id) is True
    new_token, new_expires = generate_media_token(file_uuid, hospital_id=hospital.id, expires_in=300)
    assert new_token != old_token
    assert validate_media_token(file_uuid, new_token, new_expires, hospital_id=hospital.id) is True

    # Legacy utils.s3_url_signing.rotate_pepper shim also works cleanly with hospital_id=None
    shim_res = rotate_pepper(g_cfg.id, auto=True)
    assert shim_res["s3_config_id"] == g_cfg.id
    assert shim_res["hospital_id"] is None
