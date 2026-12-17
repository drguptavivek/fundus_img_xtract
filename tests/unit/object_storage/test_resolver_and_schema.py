"""DB tests for Phase 1 schema, resolver precedence, INV-2 effective_object, and outbox constraints."""
from __future__ import annotations

import base64
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from models import (
    DiabeticRetinopathyReport,
    DirectImageUpload,
    EncounterSetImage,
    Project,
    S3Config,
    S3SyncStatus,
)
from object_storage.encryption import encrypt_storage_secret, generate_signing_pepper
from object_storage.exceptions import StorageConfigError, StorageInactiveBindingError
from object_storage.models import ProjectStorageConfig, ProjectStorageConfigEvent
from object_storage.resolver import (
    build_generation_key,
    effective_object,
    resolve_read_config,
    resolve_write_config,
)
from tests.helpers.factories import UserFactory


@pytest.fixture(autouse=True)
def _set_master_key(monkeypatch):
    monkeypatch.setenv("S3_ENCRYPTION_KEY", base64.b64encode(os.urandom(32)).decode("ascii"))
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k1")


def _make_config(
    db_session,
    *,
    admin_id: int,
    name: str,
    scope: str = "global",
    project_id: int | None = None,
    is_default_global: bool = False,
    is_active: bool = True,
    is_readable: bool = True,
    allow_pinned_overwrites: bool = True,
    is_archived: bool = False,
) -> S3Config:
    cfg = S3Config(
        scope=scope,
        project_id=project_id,
        hospital_id=None,
        provider="gcp",
        name=name,
        bucket_name=f"bucket-{uuid4().hex[:8]}",
        region="asia-south1",
        endpoint_url="https://storage.googleapis.com",
        key_prefix="eyeimgmgr",
        addressing_style="auto",
        access_key_encrypted=encrypt_storage_secret("AK", purpose="access_key"),
        secret_key_encrypted=encrypt_storage_secret("SK", purpose="secret_key"),
        url_signing_pepper=encrypt_storage_secret(generate_signing_pepper(), purpose="url_signing_pepper"),
        fallback_policy="always",
        is_default_global=is_default_global,
        is_active=is_active,
        is_readable=is_readable,
        allow_pinned_overwrites=allow_pinned_overwrites,
        is_archived=is_archived,
        created_by_id=admin_id,
    )
    db_session.add(cfg)
    db_session.flush()
    return cfg


def test_resolver_precedence_inv3_readability_and_inv5_no_silent_fallback(db_session):
    admin = UserFactory.create_admin(db_session, username=f"obj_admin_{uuid4().hex[:8]}")
    project_a = Project(title=f"Proj A {uuid4().hex[:6]}", code=f"PA{uuid4().hex[:6]}".upper())
    project_b = Project(title=f"Proj B {uuid4().hex[:6]}", code=f"PB{uuid4().hex[:6]}".upper())
    db_session.add_all([project_a, project_b])
    db_session.flush()

    global_default = _make_config(
        db_session, admin_id=admin.id, name=f"Global GCS {uuid4().hex[:6]}", scope="global", is_default_global=True
    )
    project_b_cfg = _make_config(
        db_session,
        admin_id=admin.id,
        name=f"Proj B GCS {uuid4().hex[:6]}",
        scope="project",
        project_id=project_b.id,
        is_active=True,
    )
    db_session.add(
        ProjectStorageConfig(project_id=project_b.id, s3_config_id=project_b_cfg.id, updated_by_id=admin.id)
    )
    db_session.add(
        ProjectStorageConfigEvent(
            project_id=project_b.id,
            previous_s3_config_id=None,
            new_s3_config_id=project_b_cfg.id,
            changed_by_id=admin.id,
            reason="Initial project bucket",
        )
    )
    db_session.flush()

    # Non-project and unbound project inherit default global
    assert resolve_write_config(db_session, project_id=None).id == global_default.id
    assert resolve_write_config(db_session, project_id=project_a.id).id == global_default.id
    # Explicitly bound project uses its own config
    assert resolve_write_config(db_session, project_id=project_b.id).id == project_b_cfg.id

    # Retiring project_b_cfg from new writes MUST fail visibly (INV-5), never silently fall back to global!
    project_b_cfg.is_active = False
    db_session.flush()
    with pytest.raises(StorageInactiveBindingError):
        resolve_write_config(db_session, project_id=project_b.id)

    # INV-3: retired config stays readable and allows pinned overwrites when allow_pinned_overwrites=True
    assert resolve_read_config(db_session, project_b_cfg.id).id == project_b_cfg.id
    assert resolve_write_config(db_session, project_id=project_b.id, existing_s3_config_id=project_b_cfg.id).id == project_b_cfg.id

    project_b_cfg.allow_pinned_overwrites = False
    db_session.flush()
    with pytest.raises(StorageConfigError):
        resolve_write_config(db_session, project_id=project_b.id, existing_s3_config_id=project_b_cfg.id)

    project_b_cfg.is_readable = False
    db_session.flush()
    assert resolve_read_config(db_session, project_b_cfg.id) is None


def test_only_one_default_global_allowed_by_db_constraint(db_session):
    admin = UserFactory.create_admin(db_session, username=f"obj_admin2_{uuid4().hex[:8]}")
    _make_config(db_session, admin_id=admin.id, name=f"G1 {uuid4().hex[:6]}", is_default_global=True)
    with pytest.raises(IntegrityError):
        _make_config(db_session, admin_id=admin.id, name=f"G2 {uuid4().hex[:6]}", is_default_global=True)
    db_session.rollback()


def test_sync_outbox_partial_unique_indexes_and_delete_rows(db_session):
    admin = UserFactory.create_admin(db_session, username=f"obj_admin3_{uuid4().hex[:8]}")
    cfg = _make_config(db_session, admin_id=admin.id, name=f"Outbox {uuid4().hex[:6]}")

    # Upload outbox rows support new report & attachment file_types
    up1 = S3SyncStatus(
        file_type="dr_report",
        file_id=101,
        variant="original",
        operation="upload",
        target_generation=1,
        s3_config_id=cfg.id,
        status="pending",
    )
    up2 = S3SyncStatus(
        file_type="encounter_set_attachment",
        file_id=102,
        variant="original",
        operation="upload",
        target_generation=1,
        s3_config_id=cfg.id,
        status="pending",
    )
    # Delete outbox rows allow file_id=None and distinct object_keys
    del1 = S3SyncStatus(
        file_type="deleted_object",
        file_id=None,
        variant="original",
        operation="delete",
        s3_config_id=cfg.id,
        object_key="files/a.g1.jpg",
        status="pending",
    )
    del2 = S3SyncStatus(
        file_type="deleted_object",
        file_id=None,
        variant="original",
        operation="delete",
        s3_config_id=cfg.id,
        object_key="files/b.g1.jpg",
        status="pending",
    )
    db_session.add_all([up1, up2, del1, del2])
    db_session.flush()

    # Duplicate pending delete for same (config, object_key) is rejected by partial unique index
    with pytest.raises(IntegrityError):
        db_session.add(
            S3SyncStatus(
                file_type="deleted_object",
                file_id=None,
                variant="original",
                operation="delete",
                s3_config_id=cfg.id,
                object_key="files/a.g1.jpg",
                status="pending",
            )
        )
        db_session.flush()
    db_session.rollback()


def test_effective_object_enforces_inv2_for_encounter_set_and_direct_uploads():
    # Unedited EncounterSetImage -> uses original and original thumbnail keys
    esi_unedited = SimpleNamespace(
        s3_config_id=1,
        edited_filename=None,
        s3_object_key="files/es/orig.g1.jpg",
        s3_object_key_edited=None,
        s3_object_key_thumbnail="files/es/thm_orig.g1.jpg",
        s3_object_key_edited_thumbnail=None,
    )
    assert effective_object(esi_unedited, "original").object_key == "files/es/orig.g1.jpg"
    assert effective_object(esi_unedited, "thumbnail").object_key == "files/es/thm_orig.g1.jpg"

    # Edited EncounterSetImage BEFORE async edited upload completes -> MUST NOT leak unedited S3 keys!
    esi_pending = SimpleNamespace(
        s3_config_id=1,
        edited_filename="edited_orig.jpg",
        s3_object_key="files/es/orig.g1.jpg",
        s3_object_key_edited=None,
        s3_object_key_thumbnail="files/es/thm_orig.g1.jpg",
        s3_object_key_edited_thumbnail=None,
    )
    eff_orig = effective_object(esi_pending, "original")
    eff_thumb = effective_object(esi_pending, "thumbnail")
    assert eff_orig.must_use_local is True and not eff_orig.can_use_cloud
    assert eff_thumb.must_use_local is True and not eff_thumb.can_use_cloud
    # exact_original=True is still allowed to return the unedited capture key
    assert effective_object(esi_pending, "original", exact_original=True).object_key == "files/es/orig.g1.jpg"

    # Once edited keys are synced -> returns edited & edited_thumbnail keys
    esi_synced = SimpleNamespace(
        s3_config_id=1,
        edited_filename="edited_orig.jpg",
        s3_object_key="files/es/orig.g1.jpg",
        s3_object_key_edited="files/es/edited_orig.g2.jpg",
        s3_object_key_thumbnail="files/es/thm_orig.g1.jpg",
        s3_object_key_edited_thumbnail="files/es/thm_edited_orig.g2.jpg",
    )
    assert effective_object(esi_synced, "original").object_key == "files/es/edited_orig.g2.jpg"
    assert effective_object(esi_synced, "thumbnail").object_key == "files/es/thm_edited_orig.g2.jpg"


def test_build_generation_key_is_immutable_and_deterministic():
    assert build_generation_key("files/encounter_sets/img.jpg", 0) == "files/encounter_sets/img.jpg"
    assert build_generation_key("files/encounter_sets/img.jpg", 3) == "files/encounter_sets/img.g3.jpg"
    assert build_generation_key("files/report.pdf", 12) == "files/report.g12.pdf"
