#!/usr/bin/env python3
"""Fail-closed offline review of a local paper service-DR artifact bundle.

``run_paper_service_dr_exercise.py`` retains a backup, a resumed ledger, a
report and a digest manifest, but nothing verified that bundle after the
fact. This checker recomputes every digest, requires both databases to be
real SQLite files passing ``PRAGMA integrity_check``, and requires the
report's honest scope limits and measured local RTO/RPO arithmetic to be
internally consistent (exactly one acknowledged post-backup fill missing
at restore, resumed state back at the acknowledged fill count).

It cannot attest who produced the bundle, separate physical hosts, or
production DR, and it never signs off T18.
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
REPORT_NAME = "service-recovery-report.json"
MANIFEST_NAME = "files-sha256.json"
BACKUP_NAME = "service-online-backup.sqlite3"
RESUMED_NAME = "service-resumed.sqlite3"
ALLOWED_NAMES = {REPORT_NAME, MANIFEST_NAME, BACKUP_NAME, RESUMED_NAME}
MAX_DATABASE_BYTES = 64 * 1024 * 1024
# Mirrors SOURCE_FILES in run_paper_service_dr_exercise.py; a unit test
# imports that module and fails if the two lists drift apart.
EXPECTED_SOURCE_FILES = (
    "scripts/run_paper_service_dr_exercise.py",
    "scripts/run_paper_dr_exercise.py",
    "services/quant-api/src/osiris_api/main.py",
    "services/quant-api/src/osiris_api/paper_execution.py",
    "services/quant-api/src/osiris_api/decimal_safety.py",
    "services/quant-api/src/osiris_api/risk.py",
    "services/quant-api/requirements-lock.txt",
)


def _sqlite_ok(path: Path) -> bool:
    try:
        if not 0 < path.stat().st_size <= MAX_DATABASE_BYTES:
            return False
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            tables = conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()
        return row is not None and row[0] == "ok" and tables[0] > 0
    except (OSError, sqlite3.Error):
        return False


def _fill_count(snapshot: object) -> int | None:
    if not isinstance(snapshot, dict):
        return None
    if snapshot.get("live_execution") is not False:
        return None
    if snapshot.get("broker_order_submitted") is not False:
        return None
    count = snapshot.get("fill_count")
    return count if type(count) is int and count >= 0 else None


def _is_measurement(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def verify(directory: Path, *, expected_commit: str | None = None) -> list[str]:
    errors: list[str] = []
    if expected_commit is not None and not SHA40.fullmatch(expected_commit):
        return ["invalid_expected_commit"]
    if not directory.is_dir() or directory.is_symlink():
        return ["missing_artifact_directory"]
    entries = list(directory.iterdir())
    if any(p.is_symlink() or not p.is_file() for p in entries):
        errors.append("unexpected_or_unsafe_artifact")
    if {p.name for p in entries} != ALLOWED_NAMES:
        return errors + ["missing_or_extra_artifact"]
    try:
        report = json.loads((directory / REPORT_NAME).read_text(encoding="utf-8"))
        manifest = json.loads((directory / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return errors + ["unreadable_artifact"]
    if not isinstance(report, dict) or not isinstance(manifest, dict):
        return errors + ["artifact_not_object"]
    # The manifest binds every other retained file by recomputed digest.
    if set(manifest) != ALLOWED_NAMES - {MANIFEST_NAME}:
        errors.append("manifest_file_set_mismatch")
    for name in sorted(ALLOWED_NAMES - {MANIFEST_NAME}):
        actual = hashlib.sha256((directory / name).read_bytes()).hexdigest()
        if manifest.get(name) != actual:
            errors.append("manifest_digest_mismatch_" + name)
    expected = {
        "schema": "osiris.local-paper-service-dr.v1",
        "passed": True,
        "scope": "one-local-host-disposable-authenticated-api-processes",
        "live_execution": False,
        "broker_order_submitted": False,
        "independent_hosts_verified": False,
        "production_service_recovery_verified": False,
        "rto_slo_certified": False,
        "rpo_slo_certified": False,
        "t18_release_gate_accepted": False,
        "authenticated_api_tested": True,
        "previous_process_credential_refused": True,
        "actual_primary_sigkill": True,
        "api_outage_observed": True,
        "consistent_online_backup_tested": True,
        "different_database_restore_tested": True,
        "same_loopback_port_rebound": True,
        "lost_intent_reapplied_once": True,
        "resumed_intent_replay_verified": True,
        "backup_file": BACKUP_NAME,
        "resumed_file": RESUMED_NAME,
    }
    for key, value in expected.items():
        if type(report.get(key)) is not type(value) or report.get(key) != value:
            errors.append("invalid_report_" + key)
    if "error" in report:
        errors.append("report_records_error")
    commit = report.get("candidate_commit")
    if not isinstance(commit, str) or not SHA40.fullmatch(commit):
        errors.append("invalid_candidate_commit")
    elif expected_commit is not None and commit != expected_commit:
        errors.append("candidate_commit_mismatch")
    if type(report.get("working_tree_dirty")) is not bool:
        errors.append("invalid_working_tree_dirty")
    sources = report.get("source_sha256")
    if not isinstance(sources, dict) or set(sources) != set(EXPECTED_SOURCE_FILES):
        errors.append("invalid_source_sha256_set")
    elif any(not isinstance(v, str) or not SHA256.fullmatch(v) for v in sources.values()):
        errors.append("invalid_source_sha256_digest")
    for name, field in ((BACKUP_NAME, "backup_sha256"),
                        (RESUMED_NAME, "resumed_database_sha256")):
        path = directory / name
        declared = report.get(field)
        if not isinstance(declared, str) or not SHA256.fullmatch(declared):
            errors.append("invalid_digest_" + name)
        elif hashlib.sha256(path.read_bytes()).hexdigest() != declared:
            errors.append("digest_mismatch_" + name)
        if not _sqlite_ok(path):
            errors.append("sqlite_integrity_failed_" + name)
    backup_fills = _fill_count(report.get("backup_snapshot"))
    acknowledged_fills = _fill_count(report.get("acknowledged_before_failure"))
    recovered_fills = _fill_count(report.get("recovered_before_replay"))
    resumed_fills = _fill_count(report.get("resumed_snapshot"))
    if None in (backup_fills, acknowledged_fills, recovered_fills, resumed_fills):
        errors.append("invalid_snapshot_fill_counts")
    else:
        if recovered_fills != backup_fills:
            errors.append("recovered_state_not_at_backup_point")
        if acknowledged_fills != backup_fills + 1:
            errors.append("acknowledged_state_not_one_fill_past_backup")
        if resumed_fills != acknowledged_fills:
            errors.append("resumed_state_not_at_acknowledged_point")
    missing = report.get("acknowledged_fills_missing_at_restore")
    if type(missing) is not int or missing != 1:
        errors.append("invalid_missing_fill_count")
    replays = report.get("backed_up_intent_replays_verified")
    if type(replays) is not int or replays != 2:
        errors.append("invalid_backed_up_replay_count")
    for field in (
        "measured_rto_ms_local_only",
        "recovery_point_age_at_failure_ms_local_only",
        "latest_lost_ack_age_at_failure_ms_local_only",
    ):
        if not _is_measurement(report.get(field)):
            errors.append("invalid_measurement_" + field)
    limitations = report.get("limitations")
    if (
        not isinstance(limitations, list)
        or not limitations
        or not all(isinstance(item, str) and item for item in limitations)
    ):
        errors.append("invalid_limitations")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact_directory", type=Path)
    parser.add_argument("--commit", default=None,
                        help="exact candidate commit the bundle must name")
    args = parser.parse_args()
    errors = verify(args.artifact_directory, expected_commit=args.commit)
    print(json.dumps({
        "offline_artifact_verified": not errors,
        "errors": errors,
        "independent_hosts_verified": False,
        "production_dr_verified": False,
        "t18_release_gate_accepted": False,
    }, sort_keys=True))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
