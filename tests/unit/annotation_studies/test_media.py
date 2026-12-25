from dataclasses import replace
from hashlib import sha256

import pytest
from PIL import Image
from sqlalchemy import select

from annotation_studies import media
from data_authorization.models import PROJECT_SCOPE
from models import Role



def test_pin_and_read_exact_variants(db_session, source_fixture):
    scope, row, *_, directory = source_fixture
    original = media.pin_media(db_session, **scope, source_uuid=row.uuid, variant="orig")
    edited = media.pin_media(db_session, **scope, source_uuid=row.uuid, variant="edited")
    original_bytes = (directory / row.original_filename).read_bytes()
    edited_bytes = (directory / row.edited_filename).read_bytes()
    assert original == media.PinnedMedia(row.uuid, "orig", sha256(original_bytes).hexdigest(), 3, 2, 6)
    assert edited == media.PinnedMedia(row.uuid, "edited", sha256(edited_bytes).hexdigest(), 2, 3, 1)
    assert media.read_pinned_media(db_session, **scope, media=original) == original_bytes
    assert media.read_pinned_media(db_session, **scope, media=edited) == edited_bytes

    with pytest.raises(media.StudyMediaUnavailable):
        media.read_pinned_media(db_session, **scope, media=replace(original, variant="edited"))

    (directory / row.edited_filename).unlink()
    with pytest.raises(media.StudyMediaUnavailable):
        media.read_pinned_media(db_session, **scope, media=edited)
    Image.new("RGB", (2, 3), "blue").save(directory / row.edited_filename)
    with pytest.raises(media.StudyMediaUnavailable):
        media.read_pinned_media(db_session, **scope, media=edited)


def test_project_wide_reader_still_requires_active_lab_mapping(db_session, source_fixture):
    scope, _, grant, _, _, _, other_lab, _ = source_fixture
    grant.scope_type = PROJECT_SCOPE
    grant.lab_unit_id = None
    db_session.flush()
    media.require_reader_scope(db_session, **scope)
    with pytest.raises(media.StudyMediaUnavailable):
        media.require_reader_scope(db_session, **(scope | {"lab_unit_id": other_lab.id}))


@pytest.mark.parametrize("change", [
    "grant", "mapping", "project", "user", "different_lab", "different_project",
    "lab_only", "admin", "lineage", "pii", "hidden", "cloud", "escape", "invalid_bytes",
])
def test_exact_media_denies_after_scope_or_source_change(db_session, source_fixture, change):
    scope, row, grant, mapping, project, other_project, other_lab, directory = source_fixture
    original = media.pin_media(db_session, **scope, source_uuid=row.uuid, variant="orig")
    if change == "grant":
        grant.active = False
    elif change == "mapping":
        mapping.active = False
    elif change == "project":
        project.active = False
    elif change == "user":
        scope["actor"].is_active = False
    elif change == "different_lab":
        scope["lab_unit_id"] = other_lab.id
    elif change == "different_project":
        scope["project_id"] = other_project.id
    elif change == "lab_only":
        db_session.delete(grant)
    elif change == "admin":
        admin_role = db_session.scalar(select(Role).where(Role.name == "admin"))
        scope["actor"].roles.append(admin_role)
        db_session.delete(grant)
    elif change == "lineage":
        row.project_id = other_project.id
    elif change == "pii":
        row.is_pii = True
    elif change == "hidden":
        row.visible_to_grader = False
    elif change == "cloud":
        row.s3_object_key = "private-cloud-key"
    elif change == "escape":
        stored = directory / row.original_filename
        outside = media.BASE_DIR / "outside.jpg"
        stored.rename(outside)
        stored.symlink_to(outside)
    elif change == "invalid_bytes":
        (directory / row.original_filename).write_bytes(b"invalid")
    db_session.flush()

    with pytest.raises(media.StudyMediaUnavailable, match="^Study media unavailable$"):
        media.read_pinned_media(db_session, **scope, media=original)
