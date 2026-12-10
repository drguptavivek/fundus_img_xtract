"""Typed errors for encounter exclusion."""
from __future__ import annotations


class EncounterExclusionError(RuntimeError):
    """Base error; ``status_code`` maps to the HTTP response."""

    status_code = 400
    code = "exclusion_error"


class ExclusionNotFound(EncounterExclusionError):
    status_code = 404
    code = "not_found"


class ExclusionValidationError(EncounterExclusionError):
    status_code = 400
    code = "validation_error"


class ExclusionConflict(EncounterExclusionError):
    status_code = 409
    code = "conflict"
