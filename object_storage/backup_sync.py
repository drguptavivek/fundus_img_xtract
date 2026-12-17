"""S3-only Post-Quantum (PQC) encrypted database backup upload service.

Enforces INV-6 (fail-closed PQC encryption for cloud backups):
- Local backup bundles under ``~/backups/scheduled/`` and ``~/backups/`` remain
  untouched ``0700`` ``.tar.gz`` archives for fast local recovery.
- Cloud backup copies are ALWAYS encrypted with ``age >= 1.3.1`` using hybrid
  post-quantum recipients (``age1pq1...`` -> ML-KEM-768 + X25519 + STREAM
  ChaCha20-Poly1305) before leaving the host.
- Every recipient's SHA-256 fingerprint must match the out-of-band pinned env var
  ``BACKUP_PQC_EXPECTED_FINGERPRINTS`` so tampering with the public recipients file
  fails closed.
- The upload function ONLY accepts ``EncryptedBackupArtifactDTO`` objects whose
  ciphertext header is verified to contain ``age-encryption.org/v1`` and the
  ``-> mlkem768x25519 `` stanza. There is no plaintext cloud upload path or
  ``--no-encrypt`` switch.
- App-side cloud deletes are intentionally omitted on ``backups/``; retention is
  enforced via bucket-side Object Versioning + Retention/Lifecycle rules.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from utils.log_sanitize import sanitize_log_value

from .client import upload_file_multipart
from .dto import (
    BackupRecipientDTO,
    CloudBackupBatchResultDTO,
    CloudBackupUploadDTO,
    EncryptedBackupArtifactDTO,
)
from .exceptions import BackupEncryptionError, StorageConfigError
from .resolver import get_default_global_config

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("security.audit")

MIN_AGE_VERSION: tuple[int, int, int] = (1, 3, 1)
PQ_RECIPIENT_PREFIX = "age1pq1"
AGE_HEADER_MAGIC = b"age-encryption.org/v1\n"
AGE_PQ_STANZA_PREFIX = b"-> mlkem768x25519 "
_SEMVER_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_RECIPIENT_RE = re.compile(r"^age1pq1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{20,}$")


def cloud_backup_sync_enabled() -> bool:
    """Return True when cloud backup sync is explicitly enabled via environment."""
    return (os.getenv("BACKUP_CLOUD_SYNC_ENABLED") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def recipient_fingerprint(recipient: str) -> str:
    """Return the lowercase 64-char SHA-256 hex fingerprint of an age recipient."""
    return hashlib.sha256(recipient.strip().encode("ascii")).hexdigest()


def parse_age_version(raw_output: str) -> tuple[int, int, int]:
    """Extract ``(major, minor, patch)`` from ``age --version`` output."""
    match = _SEMVER_RE.search(raw_output or "")
    if not match:
        raise BackupEncryptionError(
            f"Unable to parse age version from output: {(raw_output or '').strip()!r}"
        )
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def check_age_binary(age_bin: str | None = None) -> tuple[str, str]:
    """Locate ``age`` binary and verify its version is ``>= 1.3.1``."""
    resolved = age_bin or os.getenv("BACKUP_AGE_BIN") or shutil.which("age")
    if not resolved:
        raise BackupEncryptionError(
            "Required PQC encryption binary 'age' (>= 1.3.1) was not found on PATH or BACKUP_AGE_BIN."
        )
    try:
        proc = subprocess.run(
            [resolved, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except OSError as exc:
        raise BackupEncryptionError(f"Failed to execute age binary '{resolved}': {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BackupEncryptionError("Timed out checking age --version.") from exc

    raw = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        raise BackupEncryptionError(f"age --version failed (exit {proc.returncode}): {raw}")
    parsed = parse_age_version(raw)
    if parsed < MIN_AGE_VERSION:
        raise BackupEncryptionError(
            f"age version {parsed[0]}.{parsed[1]}.{parsed[2]} is below required "
            f"{MIN_AGE_VERSION[0]}.{MIN_AGE_VERSION[1]}.{MIN_AGE_VERSION[2]} for ML-KEM-768 PQC support."
        )
    return resolved, raw


def _parse_expected_fingerprints(raw: str | None) -> frozenset[str]:
    text = raw if raw is not None else os.getenv("BACKUP_PQC_EXPECTED_FINGERPRINTS", "")
    tokens = [
        tok.strip().lower()
        for tok in re.split(r"[\s,;]+", text or "")
        if tok.strip()
    ]
    for tok in tokens:
        if not re.fullmatch(r"[0-9a-f]{16,64}", tok):
            raise BackupEncryptionError(
                "BACKUP_PQC_EXPECTED_FINGERPRINTS entries must be 16-64 lowercase hex characters."
            )
    return frozenset(tokens)


def _read_recipients_file(path: Path) -> list[str]:
    if path.is_symlink():
        raise BackupEncryptionError(f"Refusing symlinked PQC recipients file: {path}")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise BackupEncryptionError(f"Cannot open PQC recipients file '{path}': {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BackupEncryptionError(f"PQC recipients path is not a regular file: {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise

    recipients: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        recipients.append(stripped)
    return recipients


def load_and_verify_recipients(
    *,
    recipients_file: Path | str | None = None,
    recipients_inline: Sequence[str] | None = None,
    expected_fingerprints: str | None = None,
) -> tuple[BackupRecipientDTO, ...]:
    """Load hybrid PQC recipients and verify against out-of-band pinned fingerprints.

    Fails closed if:
    - No recipients are configured.
    - Any recipient is not a valid hybrid PQ recipient (``age1pq1...``).
    - ``BACKUP_PQC_EXPECTED_FINGERPRINTS`` is missing/empty.
    - The loaded recipient fingerprints do not match the pinned set exactly.
    """
    raw_recipients: list[str] = []
    if recipients_inline is not None:
        raw_recipients = [r.strip() for r in recipients_inline if r and r.strip()]
    else:
        file_env = recipients_file or os.getenv("BACKUP_PQC_RECIPIENTS_FILE")
        inline_env = os.getenv("BACKUP_PQC_RECIPIENTS")
        if file_env:
            raw_recipients.extend(_read_recipients_file(Path(file_env)))
        if inline_env:
            for item in re.split(r"[\s,;]+", inline_env):
                if item.strip():
                    raw_recipients.append(item.strip())

    if not raw_recipients:
        raise BackupEncryptionError(
            "No PQC backup recipients configured. Set BACKUP_PQC_RECIPIENTS_FILE or BACKUP_PQC_RECIPIENTS."
        )

    deduped: list[BackupRecipientDTO] = []
    seen: set[str] = set()
    for rec in raw_recipients:
        if not rec.startswith(PQ_RECIPIENT_PREFIX) or not _RECIPIENT_RE.match(rec):
            raise BackupEncryptionError(
                "All cloud backup recipients MUST be hybrid post-quantum age recipients "
                "starting with 'age1pq1' (generated via 'age-keygen -pq')."
            )
        if rec in seen:
            continue
        seen.add(rec)
        deduped.append(BackupRecipientDTO(recipient=rec, fingerprint=recipient_fingerprint(rec)))

    pinned = _parse_expected_fingerprints(expected_fingerprints)
    if not pinned:
        raise BackupEncryptionError(
            "BACKUP_PQC_EXPECTED_FINGERPRINTS must be set to pin approved PQC backup recipient fingerprints."
        )

    unmatched_recipients: list[str] = []
    matched_pins: set[str] = set()
    for item in deduped:
        matching_pin = next((p for p in pinned if item.fingerprint.startswith(p)), None)
        if matching_pin is None:
            unmatched_recipients.append(item.fingerprint[:16])
        else:
            matched_pins.add(matching_pin)

    if unmatched_recipients:
        raise BackupEncryptionError(
            f"PQC recipient fingerprint mismatch (possible recipients file tampering): "
            f"unexpected fingerprint(s) {', '.join(unmatched_recipients)}."
        )
    if matched_pins != set(pinned):
        missing = sorted(set(pinned) - matched_pins)
        raise BackupEncryptionError(
            f"Required pinned PQC backup recipient(s) missing from recipients config: {', '.join(missing)}."
        )

    return tuple(deduped)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def verify_pqc_age_header(ciphertext_path: Path) -> None:
    """Inspect the first 4 KiB of ``ciphertext_path`` to verify age v1 + ML-KEM-768 stanza."""
    if ciphertext_path.is_symlink() or not ciphertext_path.is_file():
        raise BackupEncryptionError(f"Ciphertext file missing or unsafe: {ciphertext_path}")
    with ciphertext_path.open("rb") as handle:
        head = handle.read(4096)
    if not head.startswith(AGE_HEADER_MAGIC):
        raise BackupEncryptionError(
            f"Refusing upload: '{ciphertext_path.name}' is not a valid age-encryption.org/v1 ciphertext."
        )
    if AGE_PQ_STANZA_PREFIX not in head:
        raise BackupEncryptionError(
            f"Refusing upload: '{ciphertext_path.name}' does not contain a post-quantum 'mlkem768x25519' stanza."
        )


def encrypt_file_pqc(
    source_path: Path,
    dest_dir: Path,
    *,
    recipients: Sequence[BackupRecipientDTO],
    age_bin: str | None = None,
) -> EncryptedBackupArtifactDTO:
    """Stream-encrypt ``source_path`` into ``dest_dir/<name>.age`` with hybrid PQC age."""
    if source_path.is_symlink() or not source_path.is_file():
        raise BackupEncryptionError(f"Backup source file missing or unsafe: {source_path}")
    if not recipients:
        raise BackupEncryptionError("At least one verified PQC recipient is required.")
    resolved_bin, age_version = check_age_binary(age_bin)

    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest_dir.chmod(0o700)
    out_path = dest_dir / f"{source_path.name}.age"
    if out_path.exists():
        out_path.unlink()

    plaintext_sha256, plaintext_bytes = _sha256_file(source_path)

    cmd = [resolved_bin, "-e"]
    for rec in recipients:
        cmd.extend(["-r", rec.recipient])
    cmd.extend(["-o", str(out_path), str(source_path)])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        out_path.unlink(missing_ok=True)
        raise BackupEncryptionError(f"Failed executing age encryption: {exc}") from exc

    if proc.returncode != 0:
        out_path.unlink(missing_ok=True)
        err = (proc.stderr or proc.stdout or "").strip()
        raise BackupEncryptionError(f"age encryption failed (exit {proc.returncode}): {err}")

    out_path.chmod(0o600)
    verify_pqc_age_header(out_path)
    ciphertext_sha256, ciphertext_bytes = _sha256_file(out_path)

    return EncryptedBackupArtifactDTO(
        source_name=source_path.name,
        ciphertext_path=str(out_path),
        plaintext_sha256=plaintext_sha256,
        ciphertext_sha256=ciphertext_sha256,
        plaintext_bytes=plaintext_bytes,
        ciphertext_bytes=ciphertext_bytes,
        recipients=tuple(recipients),
        age_version=age_version,
    )


def decrypt_file_pqc(
    ciphertext_path: Path,
    output_path: Path,
    *,
    identity_file: Path,
    age_bin: str | None = None,
) -> Path:
    """Decrypt a PQC ``.age`` backup artifact using an offline private identity file."""
    resolved_bin, _ = check_age_binary(age_bin)
    verify_pqc_age_header(ciphertext_path)
    if identity_file.is_symlink() or not identity_file.is_file():
        raise BackupEncryptionError(f"Identity file missing or unsafe: {identity_file}")

    proc = subprocess.run(
        [resolved_bin, "-d", "-i", str(identity_file), "-o", str(output_path), str(ciphertext_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        output_path.unlink(missing_ok=True)
        err = (proc.stderr or proc.stdout or "").strip()
        raise BackupEncryptionError(f"age decryption failed (exit {proc.returncode}): {err}")
    output_path.chmod(0o600)
    return output_path


def upload_encrypted_backup_artifact(
    s3_config,
    artifact: EncryptedBackupArtifactDTO,
    *,
    object_key: str,
    s3_client: Any = None,
) -> CloudBackupUploadDTO:
    """INV-6 upload gate: accepts ONLY verified ``EncryptedBackupArtifactDTO`` objects."""
    if not isinstance(artifact, EncryptedBackupArtifactDTO):
        raise BackupEncryptionError("Refusing upload: artifact must be an EncryptedBackupArtifactDTO.")
    if not object_key.endswith(".age"):
        raise BackupEncryptionError("Refusing upload: cloud backup keys must end with '.age'.")

    ciphertext_path = Path(artifact.ciphertext_path)
    verify_pqc_age_header(ciphertext_path)

    fingerprints = tuple(r.fingerprint[:16] for r in artifact.recipients)
    upload_res = upload_file_multipart(
        s3_config,
        local_path=ciphertext_path,
        object_key=object_key,
        content_type="application/octet-stream",
        cache_control="no-store",
        metadata={
            "pqc-alg": "age-mlkem768x25519",
            "age-version": artifact.age_version,
            "plaintext-sha256": artifact.plaintext_sha256,
            "plaintext-bytes": str(artifact.plaintext_bytes),
            "recipient-fingerprints": ",".join(fingerprints),
        },
        s3_client=s3_client,
    )
    audit_logger.info(
        "PQC_BACKUP_UPLOADED config_id=%s bucket=%s key=%s ciphertext_bytes=%d fingerprints=%s",
        sanitize_log_value(getattr(s3_config, "id", None)),
        sanitize_log_value(upload_res.bucket),
        sanitize_log_value(upload_res.full_key),
        upload_res.size_bytes,
        sanitize_log_value(",".join(fingerprints)),
    )
    return CloudBackupUploadDTO(
        s3_config_id=s3_config.id,
        bucket=upload_res.bucket,
        object_key=object_key,
        full_key=upload_res.full_key,
        plaintext_sha256=artifact.plaintext_sha256,
        ciphertext_sha256=artifact.ciphertext_sha256,
        plaintext_bytes=artifact.plaintext_bytes,
        ciphertext_bytes=artifact.ciphertext_bytes,
        recipient_fingerprints=fingerprints,
    )


def _upload_files_to_prefix(
    db: Session,
    files: Iterable[Path],
    *,
    relative_prefix: str,
    require_cloud: bool = False,
    recipients_file: Path | str | None = None,
    recipients_inline: Sequence[str] | None = None,
    expected_fingerprints: str | None = None,
    age_bin: str | None = None,
    s3_client: Any = None,
) -> CloudBackupBatchResultDTO:
    if not require_cloud and not cloud_backup_sync_enabled():
        return CloudBackupBatchResultDTO(status="disabled", skipped_reason="BACKUP_CLOUD_SYNC_ENABLED is not true")

    s3_config = get_default_global_config(db)
    if s3_config is None:
        raise StorageConfigError(
            "Cloud backup sync is enabled, but no active Default Global cloud storage configuration exists."
        )

    recipients = load_and_verify_recipients(
        recipients_file=recipients_file,
        recipients_inline=recipients_inline,
        expected_fingerprints=expected_fingerprints,
    )
    check_age_binary(age_bin)

    file_list = [Path(p) for p in files]
    if not file_list:
        raise BackupEncryptionError("No backup files provided for PQC cloud upload.")

    uploaded: list[CloudBackupUploadDTO] = []
    clean_prefix = relative_prefix.strip("/")
    staging_dir = Path(tempfile.mkdtemp(prefix="fundus_pqc_backup_"))
    try:
        staging_dir.chmod(0o700)
        for src in file_list:
            artifact = encrypt_file_pqc(
                src,
                staging_dir,
                recipients=recipients,
                age_bin=age_bin,
            )
            try:
                object_key = f"{clean_prefix}/{src.name}.age"
                result = upload_encrypted_backup_artifact(
                    s3_config,
                    artifact,
                    object_key=object_key,
                    s3_client=s3_client,
                )
                uploaded.append(result)
            finally:
                Path(artifact.ciphertext_path).unlink(missing_ok=True)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    return CloudBackupBatchResultDTO(
        status="uploaded",
        s3_config_id=s3_config.id,
        bucket=s3_config.bucket_name,
        uploaded=tuple(uploaded),
    )


def upload_scheduled_backup_set(
    db: Session,
    bundle_dir: Path,
    *,
    tier: str,
    period: str,
    require_cloud: bool = False,
    recipients_file: Path | str | None = None,
    recipients_inline: Sequence[str] | None = None,
    expected_fingerprints: str | None = None,
    age_bin: str | None = None,
    s3_client: Any = None,
) -> CloudBackupBatchResultDTO:
    """Encrypt and upload every member of a verified scheduled backup bundle.

    Uploads ONLY ``.age`` ciphertexts under ``backups/scheduled/<tier>/<period>/``.
    Local files under ``bundle_dir`` are never modified.
    """
    if tier not in ("daily", "weekly", "monthly", "yearly"):
        raise BackupEncryptionError(f"Invalid backup tier: {tier!r}")
    if not bundle_dir.is_dir() or bundle_dir.is_symlink():
        raise BackupEncryptionError(f"Scheduled backup directory invalid: {bundle_dir}")

    members = sorted(
        item
        for item in bundle_dir.iterdir()
        if item.is_file() and not item.is_symlink() and not item.name.startswith(".")
    )
    return _upload_files_to_prefix(
        db,
        members,
        relative_prefix=f"backups/scheduled/{tier}/{period}",
        require_cloud=require_cloud,
        recipients_file=recipients_file,
        recipients_inline=recipients_inline,
        expected_fingerprints=expected_fingerprints,
        age_bin=age_bin,
        s3_client=s3_client,
    )


def upload_manual_backup_files(
    db: Session,
    files: Sequence[Path],
    *,
    timestamp: str,
    require_cloud: bool = False,
    recipients_file: Path | str | None = None,
    recipients_inline: Sequence[str] | None = None,
    expected_fingerprints: str | None = None,
    age_bin: str | None = None,
    s3_client: Any = None,
) -> CloudBackupBatchResultDTO:
    """Encrypt and upload manual backup files under ``backups/manual/<timestamp>/``."""
    clean_ts = re.sub(r"[^0-9A-Za-z_-]", "", timestamp or "")
    if not clean_ts:
        raise BackupEncryptionError("Backup timestamp is required.")
    return _upload_files_to_prefix(
        db,
        files,
        relative_prefix=f"backups/manual/{clean_ts}",
        require_cloud=require_cloud,
        recipients_file=recipients_file,
        recipients_inline=recipients_inline,
        expected_fingerprints=expected_fingerprints,
        age_bin=age_bin,
        s3_client=s3_client,
    )
