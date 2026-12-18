"""Legacy image selection: fundus images with assessed eye labels."""
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ImageRef:
    image_id: int
    image_uuid: str
    filename: str
    eye: str
    content_type: str


def select_images(encounter):
    from remote_inference.dr_dme_service import normalize_eye

    issues = []
    ambiguous = []
    supported_count = 0
    selected = []
    if encounter.encounter_verified_status != "verified":
        issues.append("Verify the ZIP encounter and its OD/OS labels first.")
    if not encounter.zip_file_id or encounter.project_id is not None or encounter.is_set_based:
        issues.append("Only legacy ZIP encounters without a project are supported here.")
    parent_hospital = encounter.lab_unit.hospital_id if encounter.lab_unit else None
    for image in sorted(encounter.encounter_files, key=lambda row: row.id):
        # Historical ZIPs may omit denormalized child scope fields. The scoped
        # parent is authoritative, as in tasks.lineage.valid_task_lineage.
        # A populated but conflicting child field must still fail closed.
        if (not encounter.lab_unit_id or not parent_hospital or image.project_id is not None
                or image.lab_unit_id not in (None, encounter.lab_unit_id)
                or image.hospital_id not in (None, parent_hospital)):
            issues.append(f"Image {image.uuid} has inconsistent lab/hospital lineage.")
        if image.is_not_gradable:
            continue
        eye = normalize_eye(image.eye_side)
        if not eye:
            ambiguous.append(f"Image {image.uuid} needs an unambiguous OD/OS label.")
        suffix = Path(image.filename or "").suffix.lower()
        content_type = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}.get(suffix)
        if not content_type:
            issues.append(f"Image {image.uuid} is not a supported JPEG/PNG fundus image.")
        else:
            supported_count += 1
        if eye and content_type:
            selected.append(ImageRef(image.id, image.uuid, image.filename, eye, content_type))
    if not selected:
        issues.extend(ambiguous)
        issues.append("No fundus images have a clear OD/OS label." if supported_count else "No supported fundus images are present.")
    return tuple(selected), tuple(issues)
