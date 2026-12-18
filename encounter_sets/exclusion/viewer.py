"""Read-only evidence viewer for an excluded EncounterSet.

The live viewer cannot open an excluded set: its rows live in the exclusion
archive and its files in the quarantine folder. This builds the same
``EncounterViewerDTO`` from the archive snapshots so the shared viewer
template renders it. Clinical results are never shown here.
"""
from __future__ import annotations

from dataclasses import dataclass
from mimetypes import guess_type
from pathlib import Path
from uuid import UUID

from flask import url_for
from sqlalchemy import select
from sqlalchemy.orm import Session

from encounter_viewer.contracts import EncounterViewerDTO, ViewerActionDTO, ViewerImageDTO
from models import BASE_DIR

from .errors import ExclusionConflict, ExclusionNotFound
from .files import QUARANTINE_REL, _safe_rel
from .models import EncounterExclusionRow
from .service import _load_exclusion

IMAGE_TABLE = "encounter_set_images"
ENCOUNTER_TABLE = "patient_encounters"
VARIANTS = frozenset({"final", "thumbnail"})


@dataclass(frozen=True)
class ExcludedImageFile:
    path: Path
    filename: str
    media_type: str


def _snapshots(db: Session, exclusion_id: int, table: str) -> list[dict]:
    rows = db.execute(
        select(EncounterExclusionRow.row_json)
        .where(
            EncounterExclusionRow.exclusion_id == exclusion_id,
            EncounterExclusionRow.table_name == table,
            EncounterExclusionRow.action == "deleted",
        )
        .order_by(EncounterExclusionRow.ordinal)
    ).scalars()
    return [dict(row) for row in rows]


def _quarantined(exclusion_uuid: str, *parts: str) -> Path | None:
    """The quarantined copy of a stored relative path, or None when unsafe/missing."""
    try:
        # The quarantine tree is anchored to the configured base directory.
        # A resolved exclusion directory must still be that exact directory.
        root = BASE_DIR.resolve() / QUARANTINE_REL / str(UUID(exclusion_uuid))
        if root.resolve() != root:
            return None
        candidate = (root / Path(*(_safe_rel(part) for part in parts))).resolve()
        if root in candidate.parents and candidate.is_file():
            return candidate
    except (ExclusionConflict, OSError, RuntimeError, TypeError, ValueError):
        return None
    return None


def _laterality(row: dict) -> str:
    raw = row.get("metadata_json") if isinstance(row.get("metadata_json"), dict) else {}
    value = str(raw.get("laterality") or raw.get("eye") or "").strip().upper()
    if value in {"OD", "RIGHT", "R", "RE"}:
        return "OD"
    if value in {"OS", "LEFT", "L", "LE"}:
        return "OS"
    return "OU"


def build_excluded_viewer(db: Session, *, user, exclusion_uuid: str) -> EncounterViewerDTO:
    exclusion = _load_exclusion(db, user, exclusion_uuid)
    encounter = next(iter(_snapshots(db, exclusion.id, ENCOUNTER_TABLE)), {})
    images: list[ViewerImageDTO] = []
    rows = []
    if exclusion.status == "excluded":
        rows = [row for row in _snapshots(db, exclusion.id, IMAGE_TABLE) if row.get("uuid") and not row.get("is_pii")]
    rows.sort(key=lambda row: (row.get("spatial_position") is None, row.get("spatial_position") or 0, row.get("id") or 0))
    for index, row in enumerate(rows, start=1):
        raw = row.get("metadata_json") if isinstance(row.get("metadata_json"), dict) else {}
        focus = raw.get("focus") or raw.get("fundus_field") or raw.get("field") or row.get("centering")
        images.append(ViewerImageDTO(
            source_type="encounter_set_image",
            source_id=int(row.get("id") or 0),
            uuid=row["uuid"],
            position=row.get("spatial_position") or index,
            laterality=_laterality(row),
            focus=str(focus) if focus not in (None, "") else None,
            camera=None,
            media_url=url_for("fundus_api.encounter_set_exclusion_image", exclusion_uuid=exclusion.uuid,
                              image_uuid=row["uuid"], variant="final"),
            thumbnail_url=url_for("fundus_api.encounter_set_exclusion_image", exclusion_uuid=exclusion.uuid,
                                  image_uuid=row["uuid"], variant="thumbnail"),
        ))
    actions: tuple[ViewerActionDTO, ...] = ()
    if exclusion.status == "restored":
        actions = (ViewerActionDTO(
            kind="live",
            label="Open live EncounterSet",
            url=url_for("verify_encounter_set.encounter_view_page", encounter_id=exclusion.original_encounter_id),
        ),)
    return EncounterViewerDTO(
        resource_kind="encounter",
        resource_id=str(exclusion.original_encounter_id),
        source_kind="encounter_set",
        capture_date=encounter.get("capture_date"),
        project_code=None,
        hospital=None,
        lab_unit=None,
        verified_status=encounter.get("encounter_verified_status"),
        can_view_clinical_results=False,
        images=tuple(images),
        actions=actions,
        metadata={
            "source": f"Excluded EncounterSet ({exclusion.status})",
            "image_count": len(images),
            "reason": exclusion.reason,
        },
    )


def resolve_excluded_image(db: Session, *, user, exclusion_uuid: str, image_uuid: str, variant: str) -> ExcludedImageFile:
    """Authorize, then locate one non-PII image file in quarantine."""
    if variant not in VARIANTS:
        raise ExclusionNotFound("Image not found.")
    exclusion = _load_exclusion(db, user, exclusion_uuid)
    if exclusion.status != "excluded":
        raise ExclusionNotFound("Image not found.")
    row = next(
        (r for r in _snapshots(db, exclusion.id, IMAGE_TABLE) if r.get("uuid") == image_uuid and not r.get("is_pii")),
        None,
    )
    folder = row.get("folder_rel") if row else None
    if not row or not folder:
        raise ExclusionNotFound("Image not found.")
    candidates: list[tuple[str, ...]] = []
    if variant == "thumbnail" and row.get("thumbnail_filename"):
        candidates.append((folder, "thumbnails", row["thumbnail_filename"]))
    if variant == "final" and row.get("edited_filename"):
        candidates.append((folder, row["edited_filename"]))
    if row.get("original_filename"):
        candidates.append((folder, row["original_filename"]))
    for parts in candidates:
        path = _quarantined(exclusion.uuid, *parts)
        if path is not None:
            media_type, encoding = guess_type(path.name)
            if media_type and media_type.startswith("image/") and media_type != "image/svg+xml" and not encoding:
                return ExcludedImageFile(path=path, filename=parts[-1], media_type=media_type)
    raise ExclusionNotFound("Image file is not available.")
