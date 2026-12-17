"""Typed DTOs forming the public contract of the object_storage module."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

StorageScope = Literal["global", "project"]
StorageProvider = Literal["aws", "gcp", "r2", "hetzner", "minio", "b2", "spaces", "other"]
AddressingStyle = Literal["auto", "virtual", "path"]
MediaVariant = Literal["original", "edited", "thumbnail", "edited_thumbnail"]


@dataclass(frozen=True)
class StorageConfigDTO:
    """Safe, non-secret representation of a cloud storage configuration."""

    id: int
    scope: str
    project_id: int | None
    provider: str
    name: str
    bucket_name: str
    region: str
    endpoint_url: str | None
    key_prefix: str
    provider_account_id: str | None
    addressing_style: str
    is_default_global: bool
    is_active: bool
    is_readable: bool
    allow_pinned_overwrites: bool
    is_archived: bool
    credentials_version: int
    created_at: datetime | None = None
    updated_at: datetime | None = None
    object_count: int = 0
    identity_locked: bool = False


@dataclass(frozen=True)
class ProjectStorageBindingDTO:
    """Effective storage binding and per-bucket distribution for a project."""

    project_id: int
    mode: Literal["default_global", "selected_global", "project_specific", "unconfigured"]
    bound_config: StorageConfigDTO | None
    effective_config: StorageConfigDTO | None
    effective_from: datetime | None
    object_counts_by_config: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class EffectiveObjectDTO:
    """Resolved cloud object pointer for a media/report row and variant.

    ``must_use_local`` is True when INV-2 forbids redirecting to an unedited
    cloud key (for example, an edited image whose edited variant has not yet
    finished uploading to cloud storage).
    """

    s3_config_id: int | None
    object_key: str | None
    variant: str
    must_use_local: bool = False
    reason: str | None = None

    @property
    def can_use_cloud(self) -> bool:
        return (not self.must_use_local) and bool(self.s3_config_id) and bool(self.object_key)


@dataclass(frozen=True)
class ObjectUploadResultDTO:
    """Metadata returned by a successful cloud object upload."""

    bucket: str
    full_key: str
    object_key: str
    size_bytes: int
    sha256: str
    etag: str | None = None
    content_type: str | None = None


@dataclass(frozen=True)
class ConnectionProbeStepDTO:
    """Single step outcome from a live storage connection probe."""

    step: str
    ok: bool
    detail: str
    duration_ms: int = 0


@dataclass(frozen=True)
class ConnectionProbeResultDTO:
    """Full Put/Head/Get/Presigned-GET/Delete connection probe outcome."""

    ok: bool
    provider: str
    bucket_name: str
    endpoint_url: str | None
    addressing_style: str
    steps: tuple[ConnectionProbeStepDTO, ...] = ()
    error: str | None = None
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class BackupRecipientDTO:
    """Validated Post-Quantum age recipient (ML-KEM-768 + X25519)."""

    recipient: str
    fingerprint: str


@dataclass(frozen=True)
class EncryptedBackupArtifactDTO:
    """Ephemeral PQC-encrypted backup file ready for multipart cloud upload."""

    source_name: str
    ciphertext_path: str
    plaintext_sha256: str
    ciphertext_sha256: str
    plaintext_bytes: int
    ciphertext_bytes: int
    recipients: tuple[BackupRecipientDTO, ...]
    age_version: str


@dataclass(frozen=True)
class CloudBackupUploadDTO:
    """Record of one PQC-encrypted backup object uploaded to cloud storage."""

    s3_config_id: int
    bucket: str
    object_key: str
    full_key: str
    plaintext_sha256: str
    ciphertext_sha256: str
    plaintext_bytes: int
    ciphertext_bytes: int
    recipient_fingerprints: tuple[str, ...]


@dataclass(frozen=True)
class CloudBackupBatchResultDTO:
    """Outcome of syncing a backup set or manual backup batch to cloud storage."""

    status: Literal["uploaded", "disabled"]
    s3_config_id: int | None = None
    bucket: str | None = None
    uploaded: tuple[CloudBackupUploadDTO, ...] = ()
    skipped_reason: str | None = None


@dataclass(frozen=True)
class EncryptionKeyStatusDTO:
    """Non-secret status of the active master encryption keyring and DB ciphertexts."""

    active_key_id: str
    previous_key_ids: tuple[str, ...]
    total_configs: int
    total_secrets: int
    secrets_by_version: dict[str, int]
    needs_reencryption_count: int


@dataclass(frozen=True)
class MasterKeyRotationResultDTO:
    """Summary returned by master key re-encryption (dry-run or applied)."""

    active_key_id: str
    dry_run: bool
    configs_scanned: int
    configs_updated: int
    secrets_reencrypted: int
    secrets_already_current: int


@dataclass(frozen=True)
class PepperRotationResultDTO:
    """Non-secret summary returned when rotating a storage config's URL signing pepper."""

    s3_config_id: int
    scope: str
    project_id: int | None
    hospital_id: int | None
    pepper_rotated_at: datetime
    grace_period_hours: int
    auto: bool = False
