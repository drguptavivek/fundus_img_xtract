"""Integration tests for Phase 2 Object Storage REST API, Project bindings, and Admin/HTMX UIs."""
from __future__ import annotations

import base64
import os
from uuid import uuid4

import pytest

from data_authorization.models import LAB_UNIT_SCOPE, PROJECT_SCOPE, ProjectRoleGrant
from models import DiabeticRetinopathyReport, PatientEncounters, Project, Role, S3SyncStatus
from object_storage.dto import ConnectionProbeResultDTO, ConnectionProbeStepDTO
from project_configuration.models import ProjectLabUnit
from tests.helpers.factories import UserFactory


@pytest.fixture(autouse=True)
def _master_key(monkeypatch):
    monkeypatch.setenv("S3_ENCRYPTION_KEY", base64.b64encode(os.urandom(32)).decode("ascii"))
    monkeypatch.setenv("S3_ENCRYPTION_KEY_ID", "k1")


def test_non_admin_denied_object_storage_api(auth_client_factory, db_session, core_test_data):
    lab_unit = db_session.merge(core_test_data["lab_unit"])
    optom = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username=f"optom_obj_{uuid4().hex[:8]}",
        lab_units=[lab_unit],
    )
    client = auth_client_factory(optom)
    resp = client.get("/api/object-storage/configs")
    assert resp.status_code in (302, 403)


def test_global_and_project_storage_lifecycle_immutability_and_bindings(
    auth_client_factory, db_session, csrf_token, core_test_data
):
    admin = UserFactory.create_admin(db_session, username=f"admin_obj_{uuid4().hex[:8]}")
    client = auth_client_factory(admin)
    headers = {"X-CSRFToken": csrf_token}

    project = Project(title=f"Cloud Proj {uuid4().hex[:6]}", code=f"CP{uuid4().hex[:6]}".upper())
    db_session.add(project)
    db_session.flush()

    # 1. Create Default Global GCS config
    r1 = client.post(
        "/api/object-storage/configs",
        json={
            "scope": "global",
            "name": f"Facility GCS {uuid4().hex[:6]}",
            "provider": "gcp",
            "bucket_name": f"facility_gcs_{uuid4().hex[:6]}",
            "region": "asia-south1",
            "access_key": "GOOG1E_KEY_1",
            "secret_key": "SECRET_1",
            "set_default_global": True,
        },
        headers=headers,
    )
    assert r1.status_code == 201, r1.get_json()
    g1 = r1.get_json()["config"]
    assert g1["scope"] == "global"
    assert g1["is_default_global"] is True
    assert g1["endpoint_url"] == "https://storage.googleapis.com"
    assert "access_key" not in g1 and "secret_key" not in g1

    # 2. Create second Global config & atomically promote as default global
    r2 = client.post(
        "/api/object-storage/configs",
        json={
            "scope": "global",
            "name": f"Backup R2 {uuid4().hex[:6]}",
            "provider": "r2",
            "provider_account_id": "acct98765",
            "bucket_name": f"backup-r2-{uuid4().hex[:6]}",
            "region": "auto",
            "access_key": "R2_KEY",
            "secret_key": "R2_SECRET",
            "set_default_global": False,
        },
        headers=headers,
    )
    assert r2.status_code == 201, r2.get_json()
    g2 = r2.get_json()["config"]
    assert g2["endpoint_url"] == "https://acct98765.r2.cloudflarestorage.com"

    promote = client.post(f"/api/object-storage/configs/{g2['id']}/set-default-global", json={}, headers=headers)
    assert promote.status_code == 200
    assert promote.get_json()["config"]["is_default_global"] is True
    # Confirm g1 is no longer default
    g1_after = client.get(f"/api/object-storage/configs/{g1['id']}").get_json()["config"]
    assert g1_after["is_default_global"] is False

    # 3. Unbound project inherits default global (g2)
    pb0 = client.get(f"/api/projects/{project.id}/storage-config")
    assert pb0.status_code == 200
    assert pb0.get_json()["project_storage_binding"]["mode"] == "default_global"
    assert pb0.get_json()["project_storage_binding"]["effective_config"]["id"] == g2["id"]

    # 4. Create project-specific config and bind immediately
    r_proj = client.post(
        "/api/object-storage/configs",
        json={
            "scope": "project",
            "project_id": project.id,
            "name": f"Proj Bucket {uuid4().hex[:6]}",
            "provider": "gcp",
            "bucket_name": f"proj.bucket.{uuid4().hex[:6]}",
            "region": "asia-south1",
            "access_key": "PROJ_AK",
            "secret_key": "PROJ_SK",
            "bind_to_project": True,
        },
        headers=headers,
    )
    assert r_proj.status_code == 201, r_proj.get_json()
    p_cfg = r_proj.get_json()["config"]
    pb1 = client.get(f"/api/projects/{project.id}/storage-config").get_json()
    assert pb1["project_storage_binding"]["mode"] == "project_specific"
    assert pb1["project_storage_binding"]["bound_config"]["id"] == p_cfg["id"]
    assert len(pb1["project_storage_history"]) == 1

    # Cannot archive while bound to project
    arch_blocked = client.post(f"/api/object-storage/configs/{p_cfg['id']}/archive", json={}, headers=headers)
    assert arch_blocked.status_code == 409

    # 5. Attach a split DR report object to p_cfg -> identity becomes locked, breakdown counts it
    enc = PatientEncounters(
        name="Test Patient",
        patient_id=f"MRN-{uuid4().hex[:6]}",
        capture_date="2026-12-17",
        project_id=project.id,
        lab_unit_id=core_test_data["lab_unit"].id,
    )
    db_session.add(enc)
    db_session.flush()
    dr_rep = DiabeticRetinopathyReport(
        patient_encounter_id=enc.id,
        result="No DR",
        report_file_name="dr_1.pdf",
        s3_config_id=p_cfg["id"],
        s3_object_key="files/dr_pdfs/dr_1.g1.pdf",
    )
    db_session.add(dr_rep)
    db_session.flush()

    detail = client.get(f"/api/object-storage/configs/{p_cfg['id']}").get_json()
    assert detail["config"]["object_count"] == 1
    assert detail["config"]["identity_locked"] is True
    assert detail["object_breakdown"]["dr_report"] == 1

    # Editing bucket_name on locked config is rejected with 409
    bad_edit = client.put(
        f"/api/object-storage/configs/{p_cfg['id']}",
        json={"bucket_name": "different-bucket-name"},
        headers=headers,
    )
    assert bad_edit.status_code == 409

    # Rotating credentials on locked config succeeds and bumps credentials_version
    good_edit = client.put(
        f"/api/object-storage/configs/{p_cfg['id']}",
        json={"name": "Renamed Project Bucket", "access_key": "NEW_AK", "secret_key": "NEW_SK"},
        headers=headers,
    )
    assert good_edit.status_code == 200
    assert good_edit.get_json()["config"]["credentials_version"] == 2

    # 6. Switch project back to default_global -> breakdown still shows 1 object in p_cfg, history has 2 events
    rebind = client.put(
        f"/api/projects/{project.id}/storage-config",
        json={"s3_config_id": "default_global", "reason": "Move back to facility store"},
        headers=headers,
    )
    assert rebind.status_code == 200
    rb_data = rebind.get_json()
    assert rb_data["binding"]["mode"] == "default_global"
    assert len(rb_data["project_storage_history"]) == 2
    assert rb_data["project_storage_breakdown"][0]["s3_config_id"] == p_cfg["id"]
    assert rb_data["project_storage_breakdown"][0]["object_count"] == 1

    # Archiving p_cfg now succeeds and preserves is_readable=True (INV-3)
    arch_ok = client.post(f"/api/object-storage/configs/{p_cfg['id']}/archive", json={}, headers=headers)
    assert arch_ok.status_code == 200
    assert arch_ok.get_json()["config"]["is_archived"] is True
    assert arch_ok.get_json()["config"]["is_readable"] is True

    # 7. Admin pages & Project HTMX workspace render cleanly with CSRF
    assert client.get("/admin/s3-configs").status_code == 200
    edit_page = client.get(f"/admin/s3-configs/{g1['id']}/edit")
    assert edit_page.status_code == 200
    assert g1["bucket_name"].encode() in edit_page.data
    assert client.get("/admin/s3-sync-dashboard").status_code == 200
    ws = client.get(f"/admin/upload-projects/{project.id}/workspace")
    assert ws.status_code == 200
    assert b"project-cloud-storage-panel" in ws.data
    assert b"csrf_token" in ws.data


def test_probe_ssrf_block_and_sync_retry_endpoints(auth_client_factory, db_session, csrf_token, monkeypatch):
    admin = UserFactory.create_admin(db_session, username=f"admin_probe_{uuid4().hex[:8]}")
    client = auth_client_factory(admin)
    headers = {"X-CSRFToken": csrf_token}

    # SSRF metadata endpoint blocked
    bad_probe = client.post(
        "/api/object-storage/configs/test-draft",
        json={
            "provider": "other",
            "bucket_name": "valid-bucket",
            "region": "us-east-1",
            "endpoint_url": "http://169.254.169.254",
            "access_key": "AK",
            "secret_key": "SK",
        },
        headers=headers,
    )
    assert bad_probe.status_code == 400

    # Mocked successful probe
    monkeypatch.setattr(
        "api.object_storage.probe_connection",
        lambda **_kw: ConnectionProbeResultDTO(
            ok=True,
            provider="gcp",
            bucket_name="bkt",
            endpoint_url="https://storage.googleapis.com",
            addressing_style="auto",
            steps=(ConnectionProbeStepDTO(step="put_object", ok=True, detail="ok", duration_ms=5),),
        ),
    )
    ok_probe = client.post(
        "/api/object-storage/configs/test-draft",
        json={"provider": "gcp", "bucket_name": "bkt", "region": "asia-south1", "access_key": "AK", "secret_key": "SK"},
        headers=headers,
    )
    assert ok_probe.status_code == 200
    assert ok_probe.get_json()["success"] is True

    # Sync stats, items & retry endpoints
    failed_item = S3SyncStatus(
        file_type="dr_report",
        file_id=9999,
        variant="original",
        operation="upload",
        status="failed",
        last_error="transient timeout",
    )
    db_session.add(failed_item)
    db_session.flush()

    stats = client.get("/api/object-storage/sync/stats").get_json()
    assert stats["totals"]["failed"] >= 1
    items = client.get("/api/object-storage/sync/items?status=failed").get_json()
    assert any(it["id"] == failed_item.id for it in items["items"])

    retry = client.post(f"/api/object-storage/sync/{failed_item.id}/retry", json={}, headers=headers)
    assert retry.status_code == 200
    assert retry.get_json()["status"] == "pending"


def _fresh_logged_in_client(app, user):
    from flask import g

    g.pop("_login_user", None)
    c = app.test_client(user=user)
    return c, {}


def test_project_admin_self_service_storage_and_isolation(
    app, db_session, core_test_data, monkeypatch
):
    admin = UserFactory.create_admin(db_session, username=f"admin_pa_{uuid4().hex[:8]}")
    admin_client, headers = _fresh_logged_in_client(app, admin)

    lab_unit = db_session.merge(core_test_data["lab_unit"])
    proj_a = Project(title=f"Proj A {uuid4().hex[:6]}", code=f"PA{uuid4().hex[:6]}".upper())
    proj_b = Project(title=f"Proj B {uuid4().hex[:6]}", code=f"PB{uuid4().hex[:6]}".upper())
    db_session.add_all([proj_a, proj_b])
    db_session.flush()
    db_session.add_all([
        ProjectLabUnit(project_id=proj_a.id, lab_unit_id=lab_unit.id, active=True),
        ProjectLabUnit(project_id=proj_b.id, lab_unit_id=lab_unit.id, active=True),
    ])

    pa_role = db_session.query(Role).filter_by(name="project_admin").first()
    if pa_role is None:
        pa_role = Role(name="project_admin")
        db_session.add(pa_role)
        db_session.flush()

    # Project-wide project_admin on proj_a
    pa_user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username=f"projadmin_{uuid4().hex[:8]}",
        lab_units=[lab_unit],
    )
    db_session.add(
        ProjectRoleGrant(
            project_id=proj_a.id,
            user_id=pa_user.id,
            role_id=pa_role.id,
            scope_type=PROJECT_SCOPE,
            lab_unit_id=None,
            active=True,
        )
    )

    # Site/lab-scoped project_admin on proj_a (must NOT be allowed whole-project storage control)
    site_pa_user = UserFactory.create_by_role(
        db_session,
        "optometrist",
        username=f"sitepa_{uuid4().hex[:8]}",
        lab_units=[lab_unit],
    )
    db_session.add(
        ProjectRoleGrant(
            project_id=proj_a.id,
            user_id=site_pa_user.id,
            role_id=pa_role.id,
            scope_type=LAB_UNIT_SCOPE,
            lab_unit_id=lab_unit.id,
            active=True,
        )
    )
    db_session.flush()

    # Admin creates a Global store + a Project B store
    g_resp = admin_client.post(
        "/api/object-storage/configs",
        json={
            "scope": "global",
            "name": f"Global GCS {uuid4().hex[:6]}",
            "provider": "gcp",
            "bucket_name": f"glob_pa_{uuid4().hex[:6]}",
            "region": "asia-south1",
            "access_key": "G_AK",
            "secret_key": "G_SK",
            "set_default_global": True,
        },
        headers=headers,
    )
    assert g_resp.status_code == 201
    g_cfg = g_resp.get_json()["config"]

    b_resp = admin_client.post(
        "/api/object-storage/configs",
        json={
            "scope": "project",
            "project_id": proj_b.id,
            "name": f"Proj B Store {uuid4().hex[:6]}",
            "provider": "gcp",
            "bucket_name": f"projb_pa_{uuid4().hex[:6]}",
            "region": "asia-south1",
            "access_key": "B_AK",
            "secret_key": "B_SK",
        },
        headers=headers,
    )
    assert b_resp.status_code == 201
    b_cfg = b_resp.get_json()["config"]

    pa_client, pa_headers = _fresh_logged_in_client(app, pa_user)
    monkeypatch.setattr(
        "api.object_storage.probe_connection",
        lambda **_kw: ConnectionProbeResultDTO(
            ok=True,
            provider="gcp",
            bucket_name="proja-bkt",
            endpoint_url="https://storage.googleapis.com",
            addressing_style="auto",
            steps=(ConnectionProbeStepDTO(step="put_object", ok=True, detail="ok", duration_ms=4),),
        ),
    )

    # 1. Project Admin sees Cloud Object Storage panel in own project workspace
    ws = pa_client.get(f"/admin/upload-projects/{proj_a.id}/workspace")
    assert ws.status_code == 200
    assert b"project-cloud-storage-panel" in ws.data
    assert b"csrf_token" in ws.data

    # 2. Project Admin can test draft, create, bind, edit, and archive their own project's store
    draft = pa_client.post(
        "/api/object-storage/configs/test-draft",
        json={
            "project_id": proj_a.id,
            "provider": "gcp",
            "bucket_name": "proja-bkt",
            "region": "asia-south1",
            "access_key": "A_AK",
            "secret_key": "A_SK",
        },
        headers=pa_headers,
    )
    assert draft.status_code == 200

    a_resp = pa_client.post(
        "/api/object-storage/configs",
        json={
            "scope": "project",
            "project_id": proj_a.id,
            "name": f"Proj A Store {uuid4().hex[:6]}",
            "provider": "gcp",
            "bucket_name": f"proja_pa_{uuid4().hex[:6]}",
            "region": "asia-south1",
            "access_key": "A_AK",
            "secret_key": "A_SK",
            "bind_to_project": True,
        },
        headers=pa_headers,
    )
    assert a_resp.status_code == 201, a_resp.get_json()
    a_cfg = a_resp.get_json()["config"]

    edit_a = pa_client.put(
        f"/api/object-storage/configs/{a_cfg['id']}",
        json={"name": "Proj A Renamed", "access_key": "A_AK2", "secret_key": "A_SK2"},
        headers=pa_headers,
    )
    assert edit_a.status_code == 200
    assert edit_a.get_json()["config"]["credentials_version"] == 2

    # Can bind back to an active Global store or Default Global
    bind_global = pa_client.put(
        f"/api/projects/{proj_a.id}/storage-config",
        json={"s3_config_id": g_cfg["id"], "reason": "Use facility GCS"},
        headers=pa_headers,
    )
    assert bind_global.status_code == 200
    assert bind_global.get_json()["binding"]["mode"] == "selected_global"

    arch_a = pa_client.post(f"/api/object-storage/configs/{a_cfg['id']}/archive", json={}, headers=pa_headers)
    assert arch_a.status_code == 200

    # 3. Project Admin is strictly blocked from global mutations, Project B, and sync ops
    assert pa_client.post(
        "/api/object-storage/configs",
        json={
            "scope": "global",
            "name": "Illegal Global",
            "provider": "gcp",
            "bucket_name": "illegal-glob-bkt",
            "region": "asia-south1",
            "access_key": "X",
            "secret_key": "Y",
        },
        headers=pa_headers,
    ).status_code == 403
    assert pa_client.put(
        f"/api/object-storage/configs/{g_cfg['id']}",
        json={"name": "Hijack Global"},
        headers=pa_headers,
    ).status_code == 403
    assert pa_client.post(
        f"/api/object-storage/configs/{g_cfg['id']}/set-default-global",
        json={},
        headers=pa_headers,
    ).status_code in (302, 403)
    assert pa_client.get(f"/api/projects/{proj_b.id}/storage-config").status_code == 403
    assert pa_client.put(
        f"/api/object-storage/configs/{b_cfg['id']}",
        json={"name": "Hijack Proj B"},
        headers=pa_headers,
    ).status_code == 403
    assert pa_client.put(
        f"/api/projects/{proj_a.id}/storage-config",
        json={"s3_config_id": b_cfg["id"]},
        headers=pa_headers,
    ).status_code in (400, 403, 409)
    assert pa_client.get("/api/object-storage/sync/stats").status_code in (302, 403)

    # 4. Lab-unit-scoped project_admin cannot change whole-project storage
    site_pa_client, site_pa_headers = _fresh_logged_in_client(app, site_pa_user)
    assert site_pa_client.get(f"/api/projects/{proj_a.id}/storage-config").status_code == 403
    assert site_pa_client.put(
        f"/api/projects/{proj_a.id}/storage-config",
        json={"s3_config_id": "default_global"},
        headers=site_pa_headers,
    ).status_code == 403
