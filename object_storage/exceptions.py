"""Typed domain exceptions for the object_storage module."""
from __future__ import annotations


class ObjectStorageError(Exception):
    """Base exception for all cloud object storage operations."""


class StorageValidationError(ObjectStorageError):
    """Invalid configuration, provider settings, endpoint URL, or object key."""


class StorageEncryptionError(ObjectStorageError):
    """Credential encryption, decryption, or master key error."""


class StorageConfigError(ObjectStorageError):
    """Configuration state, scope, immutability, or policy error."""


class StorageNotFoundError(ObjectStorageError):
    """Requested storage configuration or remote object was not found."""


class StorageInactiveBindingError(StorageConfigError):
    """Raised when a project explicitly binds an inactive or archived config.

    Enforces INV-5: never silently fall back to the Global Default bucket when
    a project has an explicit storage binding that cannot accept writes.
    """


class StorageClientError(ObjectStorageError):
    """Failure communicating with the upstream S3-compatible object store."""


class BackupEncryptionError(ObjectStorageError):
    """Fail-closed PQC backup encryption, recipient verification, or age tooling error."""
