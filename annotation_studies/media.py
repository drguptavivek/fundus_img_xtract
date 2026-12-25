"""Read only the exact local EncounterSet variant pinned for a study assignment."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from PIL import Image
from sqlalchemy import and_, or_, select

from data_authorization.models import LAB_UNIT_SCOPE, PROJECT_SCOPE, ProjectRoleGrant
from media.authorization import MediaResolutionError, MediaSourceType, resolve_media_source
from models import BASE_DIR, EncounterSetImage, Project, Role, User
from project_configuration.models import ProjectLabUnit

STUDY_READER_ROLES = frozenset({"ophthalmologist", "optometrist"})
_MAX_MEDIA_BYTES = 64 * 1024 * 1024
_MAX_MEDIA_PIXELS = 40_000_000


class StudyMediaUnavailable(LookupError):
    def __init__(self):
        super().__init__("Study media unavailable")


@dataclass(frozen=True)
class PinnedMedia:
    source_uuid: str
    variant: str
    sha256: str
    width: int
    height: int
    orientation: int


def require_reader_scope(db, *, actor, project_id, lab_unit_id, lock=False) -> None:
    """Require a current reader grant and active project/lab mapping."""
    if not getattr(actor, "is_authenticated", False) or lab_unit_id is None:
        raise StudyMediaUnavailable()
    allowed = select(ProjectRoleGrant.id).join(Role).join(User).join(Project).join(
        ProjectLabUnit, ProjectLabUnit.project_id == ProjectRoleGrant.project_id
    ).where(
        ProjectRoleGrant.user_id == actor.id,
        ProjectRoleGrant.project_id == project_id,
        ProjectRoleGrant.active.is_(True),
        Role.name.in_(STUDY_READER_ROLES),
        User.is_active.is_(True),
        Project.active.is_(True),
        ProjectLabUnit.lab_unit_id == lab_unit_id,
        ProjectLabUnit.active.is_(True),
        or_(
            ProjectRoleGrant.scope_type == PROJECT_SCOPE,
            and_(
                ProjectRoleGrant.scope_type == LAB_UNIT_SCOPE,
                ProjectRoleGrant.lab_unit_id == lab_unit_id,
            ),
        ),
    )
    if lock:
        # Hold the active scope until the attempt transaction commits.
        allowed = allowed.order_by(ProjectRoleGrant.id).limit(1).with_for_update(
            read=True, of=(ProjectRoleGrant, User, Project, ProjectLabUnit),
        )
    else:
        allowed = select(allowed.exists())
    if not db.scalar(allowed):
        raise StudyMediaUnavailable()


def pin_media(db, *, actor, project_id, lab_unit_id, source_uuid, variant) -> PinnedMedia:
    """Pin stored dimensions and EXIF orientation without transforming pixels."""
    exact, _ = _read_exact(
        db, actor=actor, project_id=project_id, lab_unit_id=lab_unit_id,
        source_uuid=source_uuid, variant=variant,
    )
    return exact


def read_pinned_media(db, *, actor, project_id, lab_unit_id, media: PinnedMedia, lock_scope=False) -> bytes:
    """Reauthorize and verify the bytes that the application will return."""
    current, payload = _read_exact(
        db, actor=actor, project_id=project_id, lab_unit_id=lab_unit_id,
        source_uuid=media.source_uuid, variant=media.variant, lock_scope=lock_scope,
    )
    if current != media:
        raise StudyMediaUnavailable()
    return payload


def _read_exact(db, *, actor, project_id, lab_unit_id, source_uuid, variant, lock_scope=False):
    require_reader_scope(db, actor=actor, project_id=project_id, lab_unit_id=lab_unit_id, lock=lock_scope)
    if variant not in ("orig", "edited"):
        raise StudyMediaUnavailable()
    try:
        source = resolve_media_source(
            db, media_uuid=source_uuid,
            expected_sources=frozenset({MediaSourceType.ENCOUNTER_SET_IMAGE}),
        )
    except MediaResolutionError:
        raise StudyMediaUnavailable() from None
    if (source.project_id, source.lab_unit_id) != (project_id, lab_unit_id):
        raise StudyMediaUnavailable()

    row = db.get(EncounterSetImage, source.source_id)
    if (
        row is None
        or row.asset_kind != "clinical_image"
        or row.is_pii
        or not row.visible_to_grader
        or row.s3_config_id is not None
        or row.s3_object_key
        or row.s3_object_key_edited
    ):
        raise StudyMediaUnavailable()
    filename = row.original_filename if variant == "orig" else row.edited_filename
    if not filename or Path(filename).name != filename or Path(row.folder_rel).is_absolute():
        raise StudyMediaUnavailable()

    try:
        root = (BASE_DIR / "files" / "encounter_sets").resolve(strict=True)
        path = (BASE_DIR / row.folder_rel / filename).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise StudyMediaUnavailable()
        with path.open("rb") as handle:
            payload = handle.read(_MAX_MEDIA_BYTES + 1)
        if len(payload) > _MAX_MEDIA_BYTES:
            raise StudyMediaUnavailable()
        with Image.open(BytesIO(payload), formats=["JPEG", "PNG"]) as image:
            width, height = image.size
            orientation = image.getexif().get(274, 1)
            if (
                type(orientation) is not int
                or orientation not in range(1, 9)
                or getattr(image, "is_animated", False)
                or width * height > _MAX_MEDIA_PIXELS
            ):
                raise StudyMediaUnavailable()
            image.load()
    except (OSError, ValueError, SyntaxError, RuntimeError, Image.DecompressionBombError):
        raise StudyMediaUnavailable() from None

    return PinnedMedia(source.uuid, variant, sha256(payload).hexdigest(), width, height, orientation), payload
