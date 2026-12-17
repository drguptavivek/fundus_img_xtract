#!/usr/bin/env python3
"""Zero-downtime master encryption key rotation CLI for Cloud Object Storage.

Usage (inside web container via Compose):
    # Generate a fresh 32-byte base64 key (for S3_ENCRYPTION_KEY)
    make script SCRIPT=scripts/rotate_object_storage_keys.py ARGS="--generate-key"

    # Inspect current keyring and DB ciphertext versions (no writes)
    make object-storage-key-status

    # Dry-run re-encryption under active S3_ENCRYPTION_KEY_ID
    make object-storage-rotate-master-key ARGS="--dry-run"

    # Re-encrypt all S3Config secrets under active S3_ENCRYPTION_KEY_ID
    make object-storage-rotate-master-key ARGS="--apply"
"""
from __future__ import annotations

import argparse
import base64
import json
import secrets
import sys
from dataclasses import asdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from db_transaction_manager import get_db_session, transaction_scope
from object_storage.exceptions import ObjectStorageError
from object_storage.key_rotation import get_encryption_key_status, rotate_master_key_secrets


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--generate-key", action="store_true", help="Generate a new 32-byte base64 S3_ENCRYPTION_KEY.")
    mode.add_argument("--status", action="store_true", help="Show active/previous key IDs and DB ciphertext version counts.")
    mode.add_argument("--dry-run", action="store_true", help="Verify all secrets decrypt and count how many need re-encryption.")
    mode.add_argument("--apply", action="store_true", help="Re-encrypt all secrets under the active S3_ENCRYPTION_KEY_ID.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    args = parser.parse_args(argv)

    if args.generate_key:
        key_b64 = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
        if args.json:
            print(json.dumps({"s3_encryption_key": key_b64}))
        else:
            print("Generated new 32-byte S3_ENCRYPTION_KEY (store in deploy.secrets.env AND offline recovery kit):")
            print(f"  S3_ENCRYPTION_KEY={key_b64}")
        return 0

    try:
        if args.status:
            with get_db_session() as db:
                status = get_encryption_key_status(db)
            payload = asdict(status)
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                print(f"Active key ID        : {status.active_key_id}")
                print(f"Previous key IDs     : {', '.join(status.previous_key_ids) or '(none)'}")
                print(f"Total S3Config rows  : {status.total_configs}")
                print(f"Total secrets        : {status.total_secrets}")
                print(f"Secrets by version   : {status.secrets_by_version}")
                print(f"Needs re-encryption  : {status.needs_reencryption_count}")
            return 0

        if args.dry_run:
            with get_db_session() as db:
                result = rotate_master_key_secrets(db, dry_run=True)
        else:
            with transaction_scope() as db:
                result = rotate_master_key_secrets(db, dry_run=False)

        payload = asdict(result)
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            label = "DRY RUN" if result.dry_run else "APPLIED"
            print(f"[{label}] Active key ID: {result.active_key_id}")
            print(f"  Configs scanned         : {result.configs_scanned}")
            print(f"  Configs updated         : {result.configs_updated}")
            print(f"  Secrets re-encrypted    : {result.secrets_reencrypted}")
            print(f"  Secrets already current : {result.secrets_already_current}")
            if not result.dry_run:
                print("Done. Verify with `make object-storage-key-status`, then remove old keys from S3_ENCRYPTION_PREVIOUS_KEYS.")
        return 0
    except ObjectStorageError as exc:
        print(f"KEY ROTATION ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
