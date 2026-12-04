#!/usr/bin/env python3
"""Verify retained synthetic paper DR artifacts; never assert production recovery."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(directory: Path) -> list[str]:
    errors = []
    report_path = directory / "local-paper-recovery-report.json"
    manifest_path = directory / "sha256-manifest.txt"
    if not report_path.is_file() or not manifest_path.is_file():
        return ["missing_report_or_manifest"]
    allowed_names = {"local-paper-recovery-report.json", "sha256-manifest.txt",
                     "local-paper-backup.sqlite3", "local-paper-restored.sqlite3"}
    try:
        entries = sorted(directory.iterdir())
        if any(p.is_symlink() or not p.is_file() or p.name not in allowed_names
               for p in entries):
            return ["unexpected_or_unsafe_artifact"]
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return ["invalid_report"]
    if not isinstance(report, dict):
        return ["invalid_report"]
    expected = {
        "schema": "osiris.local-paper-ledger-dr.v1",
        "status": "passed",
        "scope": "single-runner-temporary-sqlite-paper-ledger",
        "temporary_fixture_only": True,
        "independent_hosts_verified": False,
        "production_service_recovery_verified": False,
        "actual_backup_restore_tested": True,
        "same_runner_standby_switch_tested": True,
        "real_dr_failover_tested": False,
        "rto_slo_certified": False,
        "rpo_slo_certified": False,
        "live_execution": False,
        "broker_order_submitted": False,
        "t18_release_gate_accepted": False,
    }
    for key, value in expected.items():
        if type(report.get(key)) is not type(value) or report[key] != value:
            errors.append("invalid_report_" + key)
    for key, expected_count in (
        ("initial_fill_count", 1),
        ("restored_fill_count", 1),
        ("standby_fill_count_after_resume", 2),
    ):
        if type(report.get(key)) is not int or report[key] != expected_count:
            errors.append("invalid_report_" + key)
    commit = report.get("commit_sha")
    if not isinstance(commit, str) or len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        errors.append("invalid_commit_sha")
    files = ("local-paper-backup.sqlite3", "local-paper-restored.sqlite3")
    for field, name in (("backup_file", files[0]), ("restored_file", files[1])):
        if report.get(field) != name:
            errors.append("invalid_report_" + field)
    try:
        digests = {path.name: file_digest(path) for path in entries if path != manifest_path}
        manifest = manifest_path.read_text(encoding="utf-8")
    except (ValueError, OSError):
        return errors + ["unreadable_artifact"]
    for name, field in zip(files, ("backup_sha256", "restored_sha256")):
        if name not in digests:
            errors.append("missing_" + name)
        elif digests[name] != report.get(field):
            errors.append("digest_mismatch_" + name)
    if report.get("backup_sha256") != report.get("restored_sha256"):
        errors.append("backup_restore_digest_mismatch")
    expected_lines = [f"{digest}  {name}\n" for name, digest in digests.items()]
    if manifest != "".join(expected_lines):
        errors.append("manifest_mismatch")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact_directory", type=Path)
    args = parser.parse_args()
    errors = verify(args.artifact_directory)
    print(json.dumps({"verified": not errors, "errors": errors, "production_dr_verified": False}))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
