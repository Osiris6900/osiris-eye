#!/usr/bin/env python3
"""Verify retained synthetic paper DR artifacts; never assert production recovery.

Fail-closed offline review of one local paper-ledger drill bundle. Digest
agreement alone is not enough: both retained databases must be real SQLite
files passing ``PRAGMA integrity_check``, and the report must carry the
measured local RTO/RPO fields with internally consistent fill counts.
Bundles produced before those measurements existed fail closed here; that
is deliberate, because they cannot support an RTO/RPO statement. This
verifier cannot attest independent hosts or production DR and never
signs off T18.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3

SHA40 = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
RUN_URL = re.compile(
    r"https://github\.com/Osiris6900/osiris-eye/actions/runs/[1-9][0-9]*\Z"
)
ALLOWED_NAMES = {
    "local-paper-recovery-report.json",
    "sha256-manifest.txt",
    "local-paper-backup.sqlite3",
    "local-paper-restored.sqlite3",
}
MAX_DATABASE_BYTES = 64 * 1024 * 1024


def _sqlite_ok(path: Path) -> bool:
    try:
        if not 0 < path.stat().st_size <= MAX_DATABASE_BYTES:
            return False
        # Read-only URI so verification never mutates the retained bytes.
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            tables = conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()
        return row is not None and row[0] == "ok" and tables[0] > 0
    except (OSError, sqlite3.Error):
        return False


def _is_count(value: object, minimum: int) -> bool:
    return type(value) is int and value >= minimum


def _is_measurement(value: object) -> bool:
    return (
        type(value) in (int, float)
        and math.isfinite(value)
        and value >= 0
    )


def verify(directory: Path) -> list[str]:
    errors = []
    report_path = directory / "local-paper-recovery-report.json"
    manifest_path = directory / "sha256-manifest.txt"
    if not directory.is_dir() or directory.is_symlink():
        return ["missing_artifact_directory"]
    if not report_path.is_file() or not manifest_path.is_file():
        return ["missing_report_or_manifest"]
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return ["invalid_report"]
    if not isinstance(report, dict):
        return ["invalid_report"]
    if any(p.is_symlink() or not p.is_file() or p.name not in ALLOWED_NAMES
           for p in directory.iterdir()):
        errors.append("unexpected_or_unsafe_artifact")
    if {p.name for p in directory.iterdir()} != ALLOWED_NAMES:
        errors.append("missing_or_extra_artifact")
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
        "live_execution": False,
        "broker_order_submitted": False,
        "rto_slo_certified": False,
        "rpo_slo_certified": False,
        "lost_intent_reapplied_once": True,
        "resumed_intent_replay_verified": True,
        "t18_release_gate_accepted": False,
    }
    for key, value in expected.items():
        # Type-strict: JSON 1 must not satisfy a required true, nor 0 a false.
        if type(report.get(key)) is not type(value) or report.get(key) != value:
            errors.append("invalid_report_" + key)
    commit = report.get("commit_sha")
    if not isinstance(commit, str) or not SHA40.fullmatch(commit):
        errors.append("invalid_commit_sha")
    run_url = report.get("github_run_url")
    if run_url is not None and (
        not isinstance(run_url, str) or not RUN_URL.fullmatch(run_url)
    ):
        errors.append("invalid_github_run_url")
    files = ("local-paper-backup.sqlite3", "local-paper-restored.sqlite3")
    for field, name in (("backup_file", files[0]), ("restored_file", files[1])):
        if report.get(field) != name:
            errors.append("invalid_report_" + field)
    for name, field in zip(files, ("backup_sha256", "restored_sha256")):
        path = directory / name
        declared = report.get(field)
        if not isinstance(declared, str) or not SHA256.fullmatch(declared):
            errors.append("invalid_digest_" + name)
        if not path.is_file() or path.is_symlink():
            errors.append("missing_" + name)
            continue
        if hashlib.sha256(path.read_bytes()).hexdigest() != declared:
            errors.append("digest_mismatch_" + name)
        if not _sqlite_ok(path):
            errors.append("sqlite_integrity_failed_" + name)
    if report.get("backup_sha256") != report.get("restored_sha256"):
        errors.append("backup_restore_digest_mismatch")
    initial = report.get("initial_fill_count")
    restored = report.get("restored_fill_count")
    acknowledged = report.get("acknowledged_fill_count_before_failure")
    missing = report.get("post_backup_acknowledged_fills_missing_at_restore")
    standby = report.get("standby_fill_count_after_resume")
    if not _is_count(initial, 1):
        errors.append("invalid_initial_fill_count")
    if not _is_count(restored, 1) or restored != initial:
        errors.append("invalid_restored_fill_count")
    # The drill deliberately acknowledges exactly one fill after the backup;
    # it must be absent at restore, never reported as zero-RPO.
    if not _is_count(acknowledged, 2) or acknowledged != (initial or 0) + 1:
        errors.append("invalid_acknowledged_fill_count")
    if type(missing) is not int or missing != 1:
        errors.append("invalid_missing_fill_count")
    if not _is_count(standby, 2) or standby != (restored or 0) + 1:
        errors.append("invalid_standby_fill_count")
    if not _is_count(report.get("audit_event_count"), 1):
        errors.append("invalid_audit_event_count")
    for field in (
        "restore_elapsed_ms_local_only",
        "switch_elapsed_ms_local_only",
        "measured_rto_ms_local_only",
        "recovery_point_age_at_failure_ms_local_only",
        "latest_lost_ack_age_at_failure_ms_local_only",
    ):
        if not _is_measurement(report.get(field)):
            errors.append("invalid_measurement_" + field)
    try:
        manifest = manifest_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return errors + ["manifest_unreadable"]
    expected_lines = []
    for path in sorted(directory.iterdir()):
        if path.is_file() and not path.is_symlink() and path.name != manifest_path.name:
            expected_lines.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n")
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
