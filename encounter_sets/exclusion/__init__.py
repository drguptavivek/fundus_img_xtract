"""Exclude whole EncounterSets from the live system (any grading stage)."""
from .errors import EncounterExclusionError, ExclusionConflict, ExclusionNotFound, ExclusionValidationError
from .service import (
    IITK_SESSION,
    REMIDIO_EXAM,
    EncounterExclusionDTO,
    can_exclude_encounter,
    exclude_encounter,
    excluded_source_refs,
    get_exclusion,
    iitk_session_ref,
    list_exclusions,
    preview_exclusion,
    restore_exclusion,
)

__all__ = [
    "EncounterExclusionDTO",
    "EncounterExclusionError",
    "ExclusionConflict",
    "ExclusionNotFound",
    "ExclusionValidationError",
    "IITK_SESSION",
    "REMIDIO_EXAM",
    "can_exclude_encounter",
    "exclude_encounter",
    "excluded_source_refs",
    "get_exclusion",
    "iitk_session_ref",
    "list_exclusions",
    "preview_exclusion",
    "restore_exclusion",
]

from .requests import (  # noqa: E402
    ExclusionRequestDTO,
    GraderExclusionRequestDTO,
    approve_request,
    clear_notification_caches,
    decline_request,
    list_requests,
    request_exclusion_from_workbench,
)

__all__ += [
    "ExclusionRequestDTO",
    "GraderExclusionRequestDTO",
    "approve_request",
    "clear_notification_caches",
    "decline_request",
    "list_requests",
    "request_exclusion_from_workbench",
]

from .viewer import build_excluded_viewer, resolve_excluded_image  # noqa: E402

__all__ += ["build_excluded_viewer", "resolve_excluded_image"]
