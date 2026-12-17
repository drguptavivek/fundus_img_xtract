"""Deliver one already-authorized media object from cloud object storage or local disk.

Callers resolve and authorize the :class:`AuthorizedMediaSource` first (signed
URL, session policy, or a project sync grant); this module enforces INV-2
(``effective_object``) and INV-3 (``resolve_read_config`` checks ``is_readable``,
never ``is_active``), returning a short-lived HTTP 307 presigned redirect or
falling back to local storage.
"""

from __future__ import annotations

import logging

from flask import abort, redirect

from media.authorization import AuthorizedMediaSource, MediaSourceType
from models import DirectImageUpload, EncounterFile, EncounterFilePDF, EncounterSetImage
from object_storage.client import generate_presigned_url
from object_storage.resolver import effective_object, resolve_read_config
from utils.log_sanitize import sanitize_log_value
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
        eff = effective_object(row, variant=variant, exact_original=exact_original)
        if eff.can_use_cloud:
            s3_config = resolve_read_config(db, eff.s3_config_id)
            if s3_config is not None:
                try:
                    ttl = 120 if variant in ("thumbnail", "edited_thumbnail") else 600
                    extra_kwargs = {}
                    if resource.source_type == MediaSourceType.ENCOUNTER_FILE_PDF:
                        extra_kwargs["response_content_type"] = "application/pdf"
                        extra_kwargs["response_content_disposition"] = 'inline; filename="report.pdf"'
                    url = generate_presigned_url(
                        s3_config,
                        object_key=eff.object_key,
                        expires_in=ttl,
                        **extra_kwargs,
                    )
                    resp = redirect(url, code=307)
                    # Always revalidate authorization at Flask on every view while letting
                    # the browser cache the immutable cloud object for the bucketed URL.
                    resp.headers["Cache-Control"] = "private, no-cache"
                    return resp
                except Exception as exc:  # noqa: BLE001 - local fallback is intentional
                    logger.warning(
                        "Object storage media redirect failed uuid=%s error=%s",
                        sanitize_log_value(resource.uuid),
                        sanitize_log_value(exc),
                    )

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
