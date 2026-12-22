#!/usr/bin/env python3
"""Verify retained encrypted DR drill artifacts (#379); fail closed.

Rejects any promoted claim (independent hosts, production recovery,
certified SLOs, T18 acceptance, live trading), any plaintext SQLite
bytes in the artifact set, manifest/digest mismatches, and inconsistent
RTO/RPO arithmetic. With a key available (``OSIRIS_BACKUP_KEY`` or
``--key-file``) it additionally decrypts the backup in memory and
checks the plaintext hash and SQLite integrity; without a key it says
so explicitly instead of implying decryption was verified.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from encrypted_backup import (  # noqa: E402
    BackupError, MAGIC, SQLITE_MAGIC, load_key, verify_file,
)

ALLOWED = {"local-encrypted-dr-report.json", "sha256-manifest.txt",
           "local-paper-backup.sqlite3.enc"}


def verify(directory: Path, key: bytes | None = None) -> list[str]:
    errors: list[str] = []
    report_path = directory / "local-encrypted-dr-report.json"
    manifest_path = directory / "sha256-manifest.txt"
    if not report_path.is_file() or not manifest_path.is_file():
        return ["missing_report_or_manifest"]
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return ["invalid_report"]
    if not isinstance(report, dict):
        return ["invalid_report"]
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file() or path.name not in ALLOWED:
            errors.append("unexpected_or_unsafe_artifact")
        elif SQLITE_MAGIC in path.read_bytes():
            errors.append("plaintext_sqlite_in_artifacts_" + path.name)
    expected = {
        "schema": "osiris.local-encrypted-dr-drill.v1",
        "status": "passed",
        "scope": "single-host-temporary-sqlite-paper-ledger-encrypted-backup",
        "temporary_fixture_only": True,
        "independent_hosts_verified": False,
        "production_service_recovery_verified": False,
        "real_dr_failover_tested": False,
        "encrypted_backup_tested": True,
        "cipher": "AES-256-GCM",
        "wrong_key_restore_rejected": True,
        "duplicate_restore_rejected_same_directory": True,
        "stale_backup_restore_rejected_same_directory": True,
        "tampered_backup_restore_rejected": True,
        "partial_restore_left_no_output": True,
        "restore_guard_scope": "same_destination_directory_only",
        "plaintext_retained_in_artifacts": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "broker_order_submitted": False,
        "rto_slo_certified": False,
        "rpo_slo_certified": False,
        "t18_release_gate_accepted": False,
        "backup_file": "local-paper-backup.sqlite3.enc",
    }
    for field, value in expected.items():
        if report.get(field) != value:
            errors.append("invalid_report_" + field)
    commit = report.get("commit_sha")
    if (not isinstance(commit, str) or len(commit) != 40
            or any(c not in "0123456789abcdef" for c in commit)):
        errors.append("invalid_commit_sha")
    backup = directory / "local-paper-backup.sqlite3.enc"
    if not backup.is_file():
        errors.append("missing_encrypted_backup")
    else:
        blob = backup.read_bytes()
        if not blob.startswith(MAGIC):
            errors.append("backup_not_encrypted_format")
        if hashlib.sha256(blob).hexdigest() != report.get("backup_sha256"):
            errors.append("digest_mismatch_backup")
    for field in ("rto_target_s_declared", "rpo_target_events_declared"):
        value = report.get(field)
        if value is not None and (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value) or value < 0):
            errors.append("invalid_" + field)
    if report.get("backup_plaintext_sha256") != report.get(
            "restored_plaintext_sha256"):
        errors.append("backup_restore_plaintext_digest_mismatch")
    # RTO/RPO arithmetic must be internally consistent, never negative.
    fills = (report.get("fills_at_backup"), report.get("fills_before_failure"),
             report.get("fills_restored"))
    if not all(type(f) is int and f >= 0 for f in fills):
        errors.append("invalid_fill_counts")
    elif report.get("rpo_measured_events_local_only") != fills[1] - fills[2]:
        errors.append("rpo_event_arithmetic_mismatch")
    elif fills[2] != fills[0]:
        errors.append("restored_fills_differ_from_at_backup")
    for field in ("rto_measured_s_local_only", "rpo_measured_time_s_local_only"):
        value = report.get(field)
        if not isinstance(value, (int, float)) or isinstance(value, bool) \
                or not math.isfinite(value) or value < 0:
            errors.append("invalid_" + field)
    expected_lines = "".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
        for p in sorted(directory.iterdir())
        if p.is_file() and p != manifest_path)
    if manifest_path.read_text(encoding="utf-8") != expected_lines:
        errors.append("manifest_mismatch")
    if key is not None and backup.is_file():
        try:
            info = verify_file(backup, key)
        except BackupError as exc:
            errors.append("decrypt_verify_failed_" + str(exc))
        else:
            if info["plaintext_sha256"] != report.get(
                    "backup_plaintext_sha256"):
                errors.append("decrypted_plaintext_digest_mismatch")
            if info["key_id"] != report.get("key_id"):
                errors.append("key_id_mismatch")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact_directory", type=Path)
    parser.add_argument("--key-file", type=Path, default=None)
    parser.add_argument("--require-key", action="store_true",
                        help="fail if no key is available for decrypt-verify")
    args = parser.parse_args()
    key = None
    try:
        key = load_key(args.key_file)
    except BackupError:
        if args.require_key:
            print(json.dumps({"verified": False,
                              "errors": ["backup_key_missing"],
                              "decrypt_verified": False,
                              "production_dr_verified": False}))
            return 1
    errors = verify(args.artifact_directory, key)
    print(json.dumps({"verified": not errors, "errors": errors,
                      "decrypt_verified": key is not None and not errors,
                      "production_dr_verified": False,
                      "independent_hosts_verified": False}))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
