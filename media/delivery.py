"""Deliver one already-authorized media object from cloud object storage or local disk.

Callers resolve and authorize the :class:`AuthorizedMediaSource` first (signed
URL, session policy, or a project sync grant); this module enforces INV-2
(``effective_object``) and INV-3 (``resolve_read_config`` checks ``is_readable``,
never ``is_active``), returning a short-lived HTTP 307 presigned redirect or
falling back to local storage.
"""

from __future__ import annotations

import logging

from flask import abort

from media.authorization import AuthorizedMediaSource, MediaSourceType
from models import DirectImageUpload, EncounterFile, EncounterFilePDF, EncounterSetImage
from object_storage.delivery import try_presigned_redirect
from utils.utilsImgServe import (
    directImgEdByUUID,
    directImgFinalByUUID,
    directImgFinalThumbnailByUUID,
    directImgOrigByUUID,
    encounterImageByUUID,
    encounterImageThumbnailByUUID,
    encounterPDFByUUID,
    encounterSetImageByUUID,
    encounterSetImageEditedByUUID,
    encounterSetImageOriginalByUUID,
    encounterSetImageThumbnailByUUID,
)

logger = logging.getLogger(__name__)

_MODEL_BY_SOURCE = {
    MediaSourceType.DIRECT_IMAGE_UPLOAD: DirectImageUpload,
    MediaSourceType.ENCOUNTER_FILE: EncounterFile,
    MediaSourceType.ENCOUNTER_FILE_PDF: EncounterFilePDF,
    MediaSourceType.ENCOUNTER_SET_IMAGE: EncounterSetImage,
}


def deliver_media(
    db,
    resource: AuthorizedMediaSource,
    *,
    variant: str,
    exact_original: bool = False,
    force_local: bool = False,
):
    """Return a Flask response for ``variant`` ("original", "edited", "thumbnail").

    ``exact_original`` serves the unedited capture for ``original``; the viewer
    default prefers the edited/masked file and enforces INV-2 (falling back to
    local edited bytes whenever an edit exists locally without a synced cloud key).
    """
    model = _MODEL_BY_SOURCE.get(resource.source_type)
    row = db.get(model, resource.source_id) if model is not None else None
    if row is None:
        abort(404)

    if not force_local:
        cloud_resp = try_presigned_redirect(
            db,
            row,
            variant=variant,
            exact_original=exact_original,
            content_type="application/pdf" if resource.source_type == MediaSourceType.ENCOUNTER_FILE_PDF else None,
            inline_filename="report.pdf" if resource.source_type == MediaSourceType.ENCOUNTER_FILE_PDF else None,
        )
        if cloud_resp is not None:
            return cloud_resp

    uuid_str = resource.uuid
    if resource.source_type == MediaSourceType.DIRECT_IMAGE_UPLOAD:
        if variant == "edited":
            return directImgEdByUUID(uuid_str, preauthorized=resource)
        if variant == "thumbnail":
            return directImgFinalThumbnailByUUID(uuid_str, preauthorized=resource)
        if exact_original:
            return directImgOrigByUUID(uuid_str, preauthorized=resource)
        return directImgFinalByUUID(uuid_str, preauthorized=resource)
    if resource.source_type == MediaSourceType.ENCOUNTER_FILE:
        if variant == "thumbnail":
            return encounterImageThumbnailByUUID(uuid_str, preauthorized=resource)
        return encounterImageByUUID(uuid_str, preauthorized=resource)
    if resource.source_type == MediaSourceType.ENCOUNTER_SET_IMAGE:
        if variant == "edited":
            return encounterSetImageEditedByUUID(uuid_str, preauthorized=resource)
        if variant == "thumbnail":
            return encounterSetImageThumbnailByUUID(uuid_str, preauthorized=resource)
        if exact_original:
            return encounterSetImageOriginalByUUID(uuid_str, preauthorized=resource)
        return encounterSetImageByUUID(uuid_str, preauthorized=resource)
    return encounterPDFByUUID(uuid_str, preauthorized=resource)
