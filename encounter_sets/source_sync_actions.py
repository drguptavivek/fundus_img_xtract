"""Action names shared by the browser and upstream adapters."""

UPDATE_METADATA = "update_existing_metadata"
UPDATE_FILES = "update_existing_files"
UPDATE_FULL = "update_existing_full"
FETCH_MISSING = "historical_manual"
EXISTING_ACTIONS = frozenset({UPDATE_METADATA, UPDATE_FILES, UPDATE_FULL})
