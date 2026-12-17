"""Unit & service integration tests for S3-only PQC encrypted database backups (INV-6)."""
from __future__ import annotations

import base64
import os
import stat
import tarfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from backup_management import service as backup_service
from object_storage.backup_sync import (
    AGE_HEADER_MAGIC,
    AGE_PQ_STANZA_PREFIX,
    check_age_binary,
    decrypt_file_pqc,
    encrypt_file_pqc,
    load_and_verify_recipients,
    recipient_fingerprint,
    upload_encrypted_backup_artifact,
    upload_manual_backup_files,
    upload_scheduled_backup_set,
    verify_pqc_age_header,
)
from object_storage.dto import EncryptedBackupArtifactDTO
from object_storage.exceptions import BackupEncryptionError, StorageConfigError

SAMPLE_PQ_RECIPIENT_1 = "age1pq1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"
SAMPLE_PQ_RECIPIENT_2 = "age1pq1pppppppppppppppppppppppppppppppppppppppppppppppppppppppppp"
CLASSICAL_RECIPIENT = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"


def _make_fake_age_bin(tmp_path: Path, *, version: str = "v1.3.1", emit_pq_stanza: bool = True) -> Path:
    """Create a deterministic executable shim behaving like age v1.3.1 for unit tests."""
    script = tmp_path / f"fake_age_{version.replace('.', '_')}_{emit_pq_stanza}"
    stanza = "-> mlkem768x25519 TESTSTANZA" if emit_pq_stanza else "-> X25519 CLASSICALONLY"
    script.write_text(
        f"""#!/usr/bin/env python3
import base64, sys
args = sys.argv[1:]
if "--version" in args:
    print("{version}")
    sys.exit(0)
if "-e" in args:
    out_idx = args.index("-o") + 1
    out_path = args[out_idx]
    in_path = args[-1]
    raw = open(in_path, "rb").read()
    with open(out_path, "wb") as f:
        f.write(b"age-encryption.org/v1\\n{stanza}\\n--- MAC\\n")
        f.write(base64.b64encode(raw))
    sys.exit(0)
if "-d" in args:
    out_idx = args.index("-o") + 1
    out_path = args[out_idx]
    in_path = args[-1]
    data = open(in_path, "rb").read()
    marker = b"--- MAC\\n"
    idx = data.index(marker) + len(marker)
    with open(out_path, "wb") as f:
        f.write(base64.b64decode(data[idx:]))
    sys.exit(0)
sys.exit(2)
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


class _FakeS3Client:
    def __init__(self):
        self.uploads: list[dict] = []

    def upload_file(self, filename, bucket, key, ExtraArgs=None, Config=None):
        data = Path(filename).read_bytes()
        self.uploads.append(
            {
                "bucket": bucket,
                "key": key,
                "data": data,
                "extra_args": ExtraArgs or {},
                "config": Config,
            }
        )


def _dummy_s3_config():
    return SimpleNamespace(
        id=7,
        bucket_name="dr-facility-gcs",
        key_prefix="eyeimgmgr",
        scope="global",
        is_default_global=True,
        is_active=True,
        is_archived=False,
    )


def test_check_age_binary_rejects_old_version_and_accepts_1_3_1(tmp_path):
    old_bin = _make_fake_age_bin(tmp_path, version="v1.2.1")
    with pytest.raises(BackupEncryptionError, match="below required 1.3.1"):
        check_age_binary(str(old_bin))

    new_bin = _make_fake_age_bin(tmp_path, version="v1.3.1")
    resolved, ver = check_age_binary(str(new_bin))
    assert resolved == str(new_bin)
    assert ver == "v1.3.1"


def test_load_and_verify_recipients_enforces_pq_prefix_and_pinned_fingerprints(tmp_path):
    fp1 = recipient_fingerprint(SAMPLE_PQ_RECIPIENT_1)
    fp2 = recipient_fingerprint(SAMPLE_PQ_RECIPIENT_2)

    rec_file = tmp_path / "recipients.txt"
    rec_file.write_text(f"# primary + breakglass\n{SAMPLE_PQ_RECIPIENT_1}\n{SAMPLE_PQ_RECIPIENT_2}\n")

    # Missing pinned fingerprints -> fail closed
    with pytest.raises(BackupEncryptionError, match="BACKUP_PQC_EXPECTED_FINGERPRINTS"):
        load_and_verify_recipients(recipients_file=rec_file, expected_fingerprints="")

    # Tampered / mismatched fingerprint -> fail closed
    with pytest.raises(BackupEncryptionError, match="fingerprint mismatch"):
        load_and_verify_recipients(recipients_file=rec_file, expected_fingerprints="0" * 32)

    # Missing one pinned recipient -> fail closed
    with pytest.raises(BackupEncryptionError, match="missing from recipients config"):
        load_and_verify_recipients(
            recipients_inline=[SAMPLE_PQ_RECIPIENT_1],
            expected_fingerprints=f"{fp1[:24]},{fp2[:24]}",
        )

    # Classical X25519 recipient -> rejected
    with pytest.raises(BackupEncryptionError, match="age1pq1"):
        load_and_verify_recipients(
            recipients_inline=[CLASSICAL_RECIPIENT],
            expected_fingerprints=recipient_fingerprint(CLASSICAL_RECIPIENT),
        )

    # Symlinked recipients file -> rejected
    symlink = tmp_path / "link.txt"
    symlink.symlink_to(rec_file)
    with pytest.raises(BackupEncryptionError, match="symlink"):
        load_and_verify_recipients(recipients_file=symlink, expected_fingerprints=f"{fp1[:16]},{fp2[:16]}")

    # Valid pinned multi-recipient set -> accepted
    loaded = load_and_verify_recipients(
        recipients_file=rec_file,
        expected_fingerprints=f"{fp1[:32]},{fp2[:32]}",
    )
    assert len(loaded) == 2
    assert {r.recipient for r in loaded} == {SAMPLE_PQ_RECIPIENT_1, SAMPLE_PQ_RECIPIENT_2}


def test_encrypt_decrypt_round_trip_and_inv6_header_gate(tmp_path):
    fake_age = _make_fake_age_bin(tmp_path, version="v1.3.1", emit_pq_stanza=True)
    fp1 = recipient_fingerprint(SAMPLE_PQ_RECIPIENT_1)
    recipients = load_and_verify_recipients(
        recipients_inline=[SAMPLE_PQ_RECIPIENT_1],
        expected_fingerprints=fp1[:32],
    )

    src = tmp_path / "database.tar.gz"
    plaintext = b"SENSITIVE_SQL_DUMP_CONTENT_12345"
    src.write_bytes(plaintext)

    stage = tmp_path / "stage"
    artifact = encrypt_file_pqc(src, stage, recipients=recipients, age_bin=str(fake_age))
    ct_path = Path(artifact.ciphertext_path)
    assert ct_path.exists()
    assert stat.S_IMODE(ct_path.stat().st_mode) == 0o600
    assert plaintext not in ct_path.read_bytes()
    verify_pqc_age_header(ct_path)

    # Decrypt round trip
    identity = tmp_path / "offline.key"
    identity.write_text("AGE-SECRET-KEY-PQ-1TEST\n")
    restored = tmp_path / "restored.tar.gz"
    decrypt_file_pqc(ct_path, restored, identity_file=identity, age_bin=str(fake_age))
    assert restored.read_bytes() == plaintext

    # Non-PQ ciphertext rejected before upload
    classical_age = _make_fake_age_bin(tmp_path, version="v1.3.1", emit_pq_stanza=False)
    with pytest.raises(BackupEncryptionError, match="mlkem768x25519"):
        encrypt_file_pqc(src, tmp_path / "bad_stage", recipients=recipients, age_bin=str(classical_age))

    # Upload gate rejects non-.age keys and raw non-DTO values
    fake_s3 = _FakeS3Client()
    with pytest.raises(BackupEncryptionError, match=r"\.age"):
        upload_encrypted_backup_artifact(
            _dummy_s3_config(),
            artifact,
            object_key="backups/manual/20261217/database.tar.gz",
            s3_client=fake_s3,
        )
    with pytest.raises(BackupEncryptionError, match="EncryptedBackupArtifactDTO"):
        upload_encrypted_backup_artifact(
            _dummy_s3_config(),
            src,  # type: ignore[arg-type]
            object_key="backups/manual/20261217/database.tar.gz.age",
            s3_client=fake_s3,
        )
    assert fake_s3.uploads == []


def test_upload_scheduled_and_manual_backups_encrypts_all_files_and_cleans_temp(tmp_path, monkeypatch):
    fake_age = _make_fake_age_bin(tmp_path, version="v1.3.1", emit_pq_stanza=True)
    fp1 = recipient_fingerprint(SAMPLE_PQ_RECIPIENT_1)
    fake_s3 = _FakeS3Client()
    cfg = _dummy_s3_config()

    monkeypatch.setattr("object_storage.backup_sync.get_default_global_config", lambda _db: cfg)

    bundle = tmp_path / "daily_bundle"
    bundle.mkdir(mode=0o700)
    (bundle / "database.tar.gz").write_bytes(b"PGDUMP_BYTES")
    (bundle / "configuration.tar.gz").write_bytes(b"SECRET_ENV_BYTES")
    (bundle / "manifest.json").write_text('{"version": 1}\n')
    (bundle / "SHA256SUMS").write_text("deadbeef  database.tar.gz\n")

    batch = upload_scheduled_backup_set(
        None,  # type: ignore[arg-type]
        bundle,
        tier="daily",
        period="2026-12-17",
        require_cloud=True,
        recipients_inline=[SAMPLE_PQ_RECIPIENT_1],
        expected_fingerprints=fp1[:32],
        age_bin=str(fake_age),
        s3_client=fake_s3,
    )
    assert batch.status == "uploaded"
    assert len(batch.uploaded) == 4
    keys = {u.full_key for u in batch.uploaded}
    assert keys == {
        "eyeimgmgr/backups/scheduled/daily/2026-12-17/SHA256SUMS.age",
        "eyeimgmgr/backups/scheduled/daily/2026-12-17/configuration.tar.gz.age",
        "eyeimgmgr/backups/scheduled/daily/2026-12-17/database.tar.gz.age",
        "eyeimgmgr/backups/scheduled/daily/2026-12-17/manifest.json.age",
    }
    # Zero plaintext bytes leaked in any uploaded payload
    for up in fake_s3.uploads:
        assert up["key"].endswith(".age")
        assert up["data"].startswith(AGE_HEADER_MAGIC)
        assert AGE_PQ_STANZA_PREFIX in up["data"]
        assert b"PGDUMP_BYTES" not in up["data"]
        assert b"SECRET_ENV_BYTES" not in up["data"]
        assert up["extra_args"]["Metadata"]["pqc-alg"] == "age-mlkem768x25519"
    # Local files remain completely untouched
    assert (bundle / "database.tar.gz").read_bytes() == b"PGDUMP_BYTES"

    # Manual upload test
    fake_s3.uploads.clear()
    man = upload_manual_backup_files(
        None,  # type: ignore[arg-type]
        [bundle / "database.tar.gz"],
        timestamp="20261217_120000",
        require_cloud=True,
        recipients_inline=[SAMPLE_PQ_RECIPIENT_1],
        expected_fingerprints=fp1[:32],
        age_bin=str(fake_age),
        s3_client=fake_s3,
    )
    assert len(man.uploaded) == 1
    assert man.uploaded[0].full_key == "eyeimgmgr/backups/manual/20261217_120000/database.tar.gz.age"


def test_fail_closed_when_default_global_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("object_storage.backup_sync.get_default_global_config", lambda _db: None)
    f = tmp_path / "db.tar.gz"
    f.write_bytes(b"data")
    with pytest.raises(StorageConfigError, match="Default Global"):
        upload_manual_backup_files(None, [f], timestamp="20261217", require_cloud=True)  # type: ignore[arg-type]


def test_scheduled_backup_service_integrates_pqc_cloud_sync_leaving_local_untouched(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in backup_service.CONFIG_FILES:
        (repo / name).write_text("SECRET_VAL=do-not-leak\n")
    root = tmp_path / "backups" / "scheduled"

    def fake_dump(directory, timestamp):
        path = directory / f"backup_{timestamp}_db.tar.gz"
        sql = b"-- sql dump"
        with tarfile.open(path, "w:gz") as archive:
            member = tarfile.TarInfo(f"backup_{timestamp}_db.sql")
            member.size = len(sql)
            archive.addfile(member, BytesIO(sql))
        return path

    def fake_app(directory, timestamp, **kwargs):
        path = directory / f"backup_{timestamp}_app.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            member = tarfile.TarInfo("repo/app.py")
            member.size = 4
            archive.addfile(member, BytesIO(b"pass"))
        return path

    monkeypatch.setattr(backup_service, "create_postgresql_backup", fake_dump)
    monkeypatch.setattr(backup_service, "create_app_backup", fake_app)

    fake_age = _make_fake_age_bin(tmp_path, version="v1.3.1", emit_pq_stanza=True)
    fp1 = recipient_fingerprint(SAMPLE_PQ_RECIPIENT_1)
    fake_s3 = _FakeS3Client()
    cfg = _dummy_s3_config()

    monkeypatch.setenv("BACKUP_CLOUD_SYNC_ENABLED", "true")
    monkeypatch.setenv("BACKUP_AGE_BIN", str(fake_age))
    monkeypatch.setenv("BACKUP_PQC_RECIPIENTS", SAMPLE_PQ_RECIPIENT_1)
    monkeypatch.setenv("BACKUP_PQC_EXPECTED_FINGERPRINTS", fp1[:32])
    monkeypatch.setattr("object_storage.backup_sync.get_default_global_config", lambda _db: cfg)
    monkeypatch.setattr("object_storage.client.get_s3_client", lambda _cfg: fake_s3)

    from contextlib import contextmanager

    @contextmanager
    def _dummy_db():
        yield None

    monkeypatch.setattr("db_transaction_manager.get_db_session", _dummy_db)

    now = datetime(2026, 12, 17, 0, 1, tzinfo=timezone.utc)
    res = backup_service.run_backup(repo, root, now=now)
    assert res["status"] == "success"
    assert res["cloud_sync"]["status"] == "uploaded"
    # First run creates daily, weekly, monthly, yearly (4 tiers * 5 files = 20 .age objects)
    assert set(res["cloud_sync"]["tiers"]) == {"daily", "weekly", "monthly", "yearly"}
    assert len(res["cloud_sync"]["uploaded_keys"]) == 20
    assert all(k.endswith(".age") for k in res["cloud_sync"]["uploaded_keys"])
    # Local daily bundle still verifies cleanly as untouched plaintext .tar.gz
    backup_service.verify_bundle(root / "daily" / "2026-12-17", repo, archives=True)
