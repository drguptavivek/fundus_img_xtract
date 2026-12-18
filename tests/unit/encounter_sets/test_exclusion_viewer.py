from __future__ import annotations

from uuid import uuid4

import pytest

from encounter_sets.exclusion import build_excluded_viewer, exclude_encounter, resolve_excluded_image, restore_exclusion
from encounter_sets.exclusion import files as exclusion_files
from encounter_sets.exclusion import viewer as exclusion_viewer
from encounter_sets.exclusion.models import EncounterExclusionRequest
from models import EncounterSetImage
from tests.conftest import create_authenticated_client
from tests.helpers.factories import UserFactory
from tests.unit.encounter_sets.test_encounter_exclusion import _graded_encounter, _project_encounter


@pytest.fixture
def files_root(tmp_path, monkeypatch):
    monkeypatch.setattr(exclusion_files, "BASE_DIR", tmp_path)
    monkeypatch.setattr(exclusion_viewer, "BASE_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def excluded(db_session, core_test_data, admin_user, files_root, app):
    encounter, _package, _tasks, _users, image, folder = _graded_encounter(db_session, core_test_data, files_root)
    pii_image = EncounterSetImage(
        patient_encounter_id=encounter.id, spatial_position=7, original_filename="private.jpg",
        folder_rel=folder, is_pii=True,
    )
    db_session.add(pii_image)
    db_session.flush()
    (files_root / folder / "private.jpg").write_bytes(b"private")
    public_uuid, pii_uuid = image.uuid, pii_image.uuid
    dto = exclude_encounter(db_session, user=admin_user, encounter_uuid=encounter.uuid, reason="mixed patients")
    return dto, public_uuid, pii_uuid


def test_excluded_viewer_lists_quarantined_images(db_session, admin_user, excluded, app):
    dto, image_uuid, _pii_uuid = excluded
    with app.test_request_context():
        viewer = build_excluded_viewer(db_session, user=admin_user, exclusion_uuid=dto.uuid)
    assert [image.uuid for image in viewer.images] == [image_uuid]
    assert viewer.can_view_clinical_results is False
    assert viewer.resource_id == str(dto.original_encounter_id)


def test_excluded_image_resolves_inside_quarantine_only(db_session, admin_user, excluded, files_root):
    dto, image_uuid, _pii_uuid = excluded
    found = resolve_excluded_image(db_session, user=admin_user, exclusion_uuid=dto.uuid, image_uuid=image_uuid, variant="final")
    assert found.path.read_bytes() == b"jpg"
    assert files_root.resolve() in found.path.parents
    thumb = resolve_excluded_image(db_session, user=admin_user, exclusion_uuid=dto.uuid, image_uuid=image_uuid, variant="thumbnail")
    assert thumb.path.read_bytes() == b"thumb"


def test_excluded_viewer_and_media_enforce_reviewer_scope(db_session, app, excluded):
    dto, image_uuid, _pii_uuid = excluded
    outsider = UserFactory.create_by_role(db_session, "data_manager", username="viewer_outside_scope")
    client = create_authenticated_client(app, outsider, db_session)
    resource = f"/api/encounter-set-exclusions/{dto.uuid}"

    assert client.get(f"/verify_encounter_set/exclusions/view/{dto.uuid}").status_code == 404
    response = client.get(f"{resource}/viewer")
    assert response.status_code == 404
    assert response.get_json()["error"] == "not_found"
    assert client.get(f"{resource}/images/{image_uuid}").status_code == 404


def test_excluded_viewer_json_htmx_and_file_responses(db_session, app, admin_user, excluded):
    dto, image_uuid, pii_uuid = excluded
    client = create_authenticated_client(app, admin_user, db_session)
    resource = f"/api/encounter-set-exclusions/{dto.uuid}"
    image_url = f"{resource}/images/{image_uuid}"

    page = client.get("/verify_encounter_set/exclusions")
    assert page.status_code == 200
    assert f'href="/verify_encounter_set/exclusions/view/{dto.uuid}"' in page.get_data(as_text=True)
    assert client.get(f"/verify_encounter_set/exclusions/view/{dto.uuid}").status_code == 200

    response = client.get(f"{resource}/viewer")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.get_json()["can_view_clinical_results"] is False
    assert [image["uuid"] for image in response.get_json()["images"]] == [image_uuid]
    partial = client.get(f"{resource}/viewer", headers={"HX-Request": "true"})
    assert partial.status_code == 200
    assert "HX-Request" in partial.vary
    assert image_uuid in partial.get_data(as_text=True)
    assert pii_uuid not in partial.get_data(as_text=True)
    assert client.get(f"{resource}/viewer", query_string={"selected_image_uuid": pii_uuid}).status_code == 400

    original = client.get(image_url)
    assert original.status_code == 200
    assert original.data == b"jpg"
    assert original.mimetype == "image/jpeg"
    assert original.headers["Cache-Control"] == "private, no-store"
    assert client.get(image_url, query_string={"variant": "thumbnail"}).data == b"thumb"
    assert client.get(image_url, query_string={"variant": "invalid"}).status_code == 404
    assert client.get(f"{resource}/images/{pii_uuid}").status_code == 404
    assert client.get(f"{resource}/images/unknown").status_code == 404


def test_excluded_image_missing_or_outside_quarantine_returns_404(db_session, app, admin_user, excluded, files_root):
    dto, image_uuid, _pii_uuid = excluded
    client = create_authenticated_client(app, admin_user, db_session)
    image_url = f"/api/encounter-set-exclusions/{dto.uuid}/images/{image_uuid}"
    original = resolve_excluded_image(db_session, user=admin_user, exclusion_uuid=dto.uuid, image_uuid=image_uuid, variant="final")
    original.path.unlink()
    assert client.get(image_url).status_code == 404

    outside_file = files_root / "unrelated.jpg"
    outside_file.write_bytes(b"unrelated test fixture")
    original.path.symlink_to(outside_file)
    assert client.get(image_url).status_code == 404
    assert outside_file.read_bytes() == b"unrelated test fixture"


def test_resolved_paths_refuse_invalid_relative_components(files_root):
    archive_uuid = str(uuid4())
    assert exclusion_viewer._quarantined(archive_uuid, "..", "fixture.jpg") is None
    assert exclusion_viewer._quarantined(archive_uuid, str(files_root / "fixture.jpg")) is None


def test_restored_exclusion_links_to_live_viewer(db_session, app, admin_user, excluded):
    dto, image_uuid, _pii_uuid = excluded
    restore_exclusion(db_session, user=admin_user, exclusion_uuid=dto.uuid)
    client = create_authenticated_client(app, admin_user, db_session)
    resource = f"/api/encounter-set-exclusions/{dto.uuid}"
    live_link = f"/verify_encounter_set/exclusions/encounter/{dto.original_encounter_id}/view"
    response = client.get(f"{resource}/viewer")
    assert response.status_code == 200
    assert response.get_json()["images"] == []
    assert response.get_json()["actions"][0]["url"] == live_link
    assert client.get(f"{resource}/images/{image_uuid}").status_code == 404
    assert f'href="{live_link}"' in client.get("/verify_encounter_set/exclusions").get_data(as_text=True)
    assert client.get(live_link).status_code == 200


@pytest.mark.parametrize("role_name", ["project_pi", "project_admin", "data_manager"])
def test_scoped_project_reviewer_can_open_pending_request_viewer(db_session, core_test_data, app, role_name):
    encounter, reviewer = _project_encounter(db_session, core_test_data, role_name)
    image = EncounterSetImage(
        patient_encounter_id=encounter.id, spatial_position=1, original_filename="review.jpg",
        folder_rel="files/test-exclusion-review", project_id=encounter.project_id,
    )
    db_session.add_all([
        image,
        EncounterExclusionRequest(
            patient_encounter_id=encounter.id, encounter_uuid=encounter.uuid,
            project_id=encounter.project_id, lab_unit_id=encounter.lab_unit_id,
            role_slot="resident", reason="Review this EncounterSet",
        ),
    ])
    db_session.flush()
    client = create_authenticated_client(app, reviewer, db_session)
    page_url = f"/verify_encounter_set/exclusions/encounter/{encounter.id}/view"
    viewer_url = f"/api/encounter-viewer/encounters/{encounter.id}"

    response = client.get("/verify_encounter_set/exclusions")
    assert response.status_code == 200
    assert 'href="/verify_encounter_set/exclusions">Excluded Encounter Sets</a>' in response.get_data(as_text=True)
    assert f'href="{page_url}"' in response.get_data(as_text=True)
    page = client.get(page_url)
    assert page.status_code == 200
    assert f'hx-get="{viewer_url}"' in page.get_data(as_text=True)
    viewer = client.get(viewer_url, headers={"HX-Request": "true"})
    assert viewer.status_code == 200
    assert image.uuid in viewer.get_data(as_text=True)
