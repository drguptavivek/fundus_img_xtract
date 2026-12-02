"""Legacy image selection: every fundus image, with assessed eye labels."""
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
    selected = []
    if encounter.encounter_verified_status != "verified":
        issues.append("Verify the ZIP encounter and its OD/OS labels first.")
    if not encounter.zip_file_id or encounter.project_id is not None or encounter.is_set_based:
        issues.append("Only legacy ZIP encounters without a project are supported here.")
    for image in sorted(encounter.encounter_files, key=lambda row: row.id):
        if (image.project_id is not None or image.lab_unit_id != encounter.lab_unit_id
                or not image.hospital_id or not encounter.lab_unit
                or image.hospital_id != encounter.lab_unit.hospital_id):
            issues.append(f"Image {image.uuid} has inconsistent lab/hospital lineage.")
        eye = normalize_eye(image.eye_side)
        if not eye:
            issues.append(f"Image {image.uuid} needs an unambiguous OD/OS label.")
        suffix = Path(image.filename or "").suffix.lower()
        content_type = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}.get(suffix)
        if not content_type:
            issues.append(f"Image {image.uuid} is not a supported JPEG/PNG fundus image.")
        if eye and content_type:
            selected.append(ImageRef(image.id, image.uuid, image.filename, eye, content_type))
    if not selected:
        issues.append("No supported fundus images are present.")
    return tuple(selected), tuple(issues)
