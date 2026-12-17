#!/usr/bin/env python3
"""Generate or verify hybrid Post-Quantum (ML-KEM-768 + X25519) age keys for cloud backups.

Usage:
    # Generate a new PQ keypair (prints private key once or writes 0600 file on offline machine)
    uv run scripts/backup_pqc_keygen.py generate --identity-out /path/to/offline_backup.key --recipient-out /etc/fundus/backup_pqc.pub

    # Verify configured BACKUP_PQC_RECIPIENTS_FILE + BACKUP_PQC_EXPECTED_FINGERPRINTS + age >= 1.3.1
    uv run scripts/backup_pqc_keygen.py verify
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from object_storage.backup_sync import (
    PQ_RECIPIENT_PREFIX,
    check_age_binary,
    load_and_verify_recipients,
    recipient_fingerprint,
)
from object_storage.exceptions import BackupEncryptionError


def _cmd_generate(args: argparse.Namespace) -> int:
    age_bin, version = check_age_binary(args.age_bin)
    keygen_bin = args.age_keygen_bin or str(Path(age_bin).with_name("age-keygen"))
    if not Path(keygen_bin).exists():
        keygen_bin = shutil.which("age-keygen") or ""
    if not keygen_bin:
        raise BackupEncryptionError("age-keygen binary was not found alongside age or on PATH.")

    proc = subprocess.run([keygen_bin, "-pq"], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise BackupEncryptionError(f"age-keygen -pq failed: {(proc.stderr or proc.stdout).strip()}")

    output = proc.stdout
    recipient = None
    for line in output.splitlines():
        if "public key:" in line:
            candidate = line.split("public key:", 1)[1].strip()
            if candidate.startswith(PQ_RECIPIENT_PREFIX):
                recipient = candidate
                break
    if not recipient:
        raise BackupEncryptionError("Could not locate 'age1pq1...' public key in age-keygen -pq output.")

    fp = recipient_fingerprint(recipient)

    if args.identity_out:
        id_path = Path(args.identity_out)
        if id_path.exists() and not args.force:
            raise BackupEncryptionError(f"Refusing to overwrite existing identity file: {id_path}")
        id_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(id_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(output)
        print(f"Wrote PRIVATE PQC identity (mode 0600) to: {id_path}")
        print("IMPORTANT: Move this private key OFFLINE (password manager / encrypted USB / paper) and remove it from the server!")
    else:
        print("=" * 72)
        print("PRIVATE PQC IDENTITY — STORE OFFLINE IMMEDIATELY, NEVER ON THE SERVER:")
        print("=" * 72)
        print(output.rstrip())
        print("=" * 72)

    if args.recipient_out:
        rec_path = Path(args.recipient_out)
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if args.append_recipient else "w"
        with rec_path.open(mode, encoding="utf-8") as handle:
            handle.write(f"{recipient}\n")
        rec_path.chmod(0o644)
        print(f"Wrote PUBLIC PQC recipient to: {rec_path}")

    print(f"\nVerified age binary: {version}")
    print(f"Public recipient : {recipient}")
    print(f"SHA-256 full     : {fp}")
    print(f"Pin in deploy.secrets.env / deploy.config.env:")
    print(f"  BACKUP_CLOUD_SYNC_ENABLED=true")
    if args.recipient_out:
        print(f"  BACKUP_PQC_RECIPIENTS_FILE={Path(args.recipient_out).resolve()}")
    else:
        print(f"  BACKUP_PQC_RECIPIENTS={recipient}")
    print(f"  BACKUP_PQC_EXPECTED_FINGERPRINTS={fp[:32]}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    age_bin, version = check_age_binary(args.age_bin)
    recipients = load_and_verify_recipients(
        recipients_file=args.recipients_file,
        expected_fingerprints=args.expected_fingerprints,
    )
    print(f"OK: age binary '{age_bin}' ({version}) supports hybrid ML-KEM-768 + X25519.")
    print(f"OK: Verified {len(recipients)} pinned PQC recipient(s):")
    for rec in recipients:
        print(f"  - {rec.recipient[:24]}... (sha256={rec.fingerprint[:32]})")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="Generate a new hybrid PQ age keypair (age-keygen -pq).")
    gen.add_argument("--identity-out", help="Write 0600 private key to this path (use offline storage).")
    gen.add_argument("--recipient-out", help="Write public age1pq1... recipient to this file.")
    gen.add_argument("--append-recipient", action="store_true", help="Append to recipient file for multi-recipient setup.")
    gen.add_argument("--force", action="store_true", help="Overwrite existing --identity-out.")
    gen.add_argument("--age-bin", default=None)
    gen.add_argument("--age-keygen-bin", default=None)

    ver = sub.add_parser("verify", help="Verify age >= 1.3.1, PQ recipients, and pinned fingerprints.")
    ver.add_argument("--recipients-file", default=None)
    ver.add_argument("--expected-fingerprints", default=None)
    ver.add_argument("--age-bin", default=None)

    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            return _cmd_generate(args)
        return _cmd_verify(args)
    except BackupEncryptionError as exc:
        print(f"PQC BACKUP CONFIG ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
