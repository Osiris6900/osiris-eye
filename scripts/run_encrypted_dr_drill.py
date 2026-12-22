#!/usr/bin/env python3
"""Encrypted-backup restore drill with measured local RTO/RPO (#379).

Single-host fixture drill: build a throwaway paper ledger, take an
AES-256-GCM encrypted backup, commit one more paper fill *after* the
backup (so RPO loss is real and measurable), destroy the primary,
restore from the encrypted backup only, and measure:

- RTO: failure injection -> restored ledger healthy (recover +
  reconcile + snapshot equals the at-backup snapshot).
- RPO (events): fills durable before failure minus fills recovered.
- RPO (time): failure time minus backup completion (recovery point).

Also proves fail-closed behaviour in-drill: a wrong key cannot restore,
a tampered backup cannot restore, a corrupt-SQLite payload leaves no
partial output, restoring the same backup twice into the same directory
is refused (duplicate/split-brain guard), restoring an older backup
after the recovery point is refused (stale rollback guard), and the
retained artifact contains no plaintext SQLite bytes. The duplicate/
stale guard is scoped to one destination directory on this host; it is
not cross-host fencing.

Scope honesty: this is single-host evidence only.
``independent_hosts_verified`` is always false and no SLO is certified;
the independently hosted two-machine drill with pre-agreed targets
(docs/external-packets/322-379-dr-drill-worksheet.md) remains the
external remainder for #379/#322. PAPER-ONLY throughout.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from encrypted_backup import (  # noqa: E402
    BackupError, RECEIPT_PREFIX, SQLITE_MAGIC, backup_file,
    encrypt_backup, key_fingerprint, load_key, restore_file,
)

from osiris_api.paper_execution import (  # noqa: E402
    initialize_paper_account, reconcile, recover, snapshot,
    submit_paper_order,
)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _assert_paper_only(payload: dict) -> None:
    if payload.get("live_execution") is not False:
        raise RuntimeError("live_execution_not_disabled")
    if payload.get("broker_order_submitted") is not False:
        raise RuntimeError("broker_order_submission_not_disabled")


def run(output: Path, key: bytes, rto_target_s: float | None = None,
        rpo_target_events: int | None = None) -> dict:
    from osiris_api.control_plane.clock import use_labelled_process_clock

    for target in (rto_target_s, rpo_target_events):
        if target is not None and (
                not isinstance(target, (int, float))
                or isinstance(target, bool)
                or not math.isfinite(target) or target < 0):
            raise RuntimeError("invalid_declared_dr_target")
    use_labelled_process_clock()
    if os.getenv("OSIRIS_ENABLE_LIVE_EXECUTION"):
        raise RuntimeError("live_execution_environment_refused")
    if output.exists() and any(output.iterdir()):
        raise RuntimeError("output_dir_not_empty_refusing")
    output.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    observed = (now - timedelta(seconds=10)).isoformat()
    timestamp = now.isoformat()
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True).strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise RuntimeError("exact_git_commit_required") from exc
    if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        raise RuntimeError("invalid_git_commit")

    with tempfile.TemporaryDirectory(prefix="osiris-enc-dr-") as tmp:
        root = Path(tmp)
        primary = root / "primary.sqlite3"
        backup = output / "local-paper-backup.sqlite3.enc"
        os.environ["OSIRIS_PAPER_EXECUTION_DB"] = str(primary)
        initialize_paper_account("1000")
        older_backup = root / "older-backup.sqlite3.enc"
        backup_file(primary, older_backup, key)
        fill1 = submit_paper_order(
            client_order_id="enc-dr-fixture-1", symbol="BTC", side="BUY",
            quantity="1", price="100", fee="1",
            observed_at=observed, now=timestamp)
        _assert_paper_only(fill1)
        if fill1.get("status") != "filled":
            raise RuntimeError("fixture_order_not_filled")
        at_backup = snapshot()
        _assert_paper_only(at_backup)
        if at_backup["fill_count"] != 1 or not reconcile()["passed"]:
            raise RuntimeError("fixture_ledger_not_reconciled")

        backup_info = backup_file(primary, backup, key)
        backup_done_wall = datetime.now(timezone.utc)
        blob = backup.read_bytes()
        if SQLITE_MAGIC in blob:
            raise RuntimeError("plaintext_sqlite_bytes_in_encrypted_backup")

        # Wrong key must fail closed and leave no output.
        wrong_dest = root / "wrong-key-restore.sqlite3"
        try:
            restore_file(backup, wrong_dest, os.urandom(32))
            raise RuntimeError("wrong_key_restore_succeeded")
        except BackupError:
            pass
        if wrong_dest.exists():
            raise RuntimeError("wrong_key_restore_left_partial_output")

        # One more durable fill after the backup: this is the RPO loss.
        fill2 = submit_paper_order(
            client_order_id="enc-dr-fixture-2", symbol="BTC", side="BUY",
            quantity="1", price="100", fee="0",
            observed_at=observed, now=timestamp)
        _assert_paper_only(fill2)
        before_failure = snapshot()
        if before_failure["fill_count"] != 2 or not reconcile()["passed"]:
            raise RuntimeError("pre_failure_ledger_not_reconciled")

        # Failure injection: primary destroyed. RTO clock starts.
        failure_wall = datetime.now(timezone.utc)
        failure_mono = time.monotonic()
        primary.unlink()

        restored_path = root / "restored.sqlite3"
        restore_info = restore_file(backup, restored_path, key)
        if restore_info["plaintext_sha256"] != backup_info["plaintext_sha256"]:
            raise RuntimeError("restored_hash_mismatch")
        os.environ["OSIRIS_PAPER_EXECUTION_DB"] = str(restored_path)
        recovery = recover()
        restored = snapshot()
        _assert_paper_only(restored)
        if recovery.get("audit_ok") is not True or not reconcile()["passed"]:
            raise RuntimeError("restored_ledger_not_reconciled")
        if restored != at_backup:
            raise RuntimeError("restored_ledger_differs_from_at_backup_snapshot")
        healthy_mono = time.monotonic()

        # Fail-closed scenarios, after the RTO clock stops so they do
        # not inflate the measured recovery time. Each must refuse and
        # leave no destination file behind.
        def _refused(source: Path, dest: Path, use_key: bytes) -> bool:
            try:
                restore_file(source, dest, use_key)
            except BackupError:
                return not dest.exists()
            return False

        duplicate_dest = root / "duplicate-restore.sqlite3"
        duplicate_rejected = _refused(backup, duplicate_dest, key)
        stale_dest = root / "stale-restore.sqlite3"
        stale_rejected = _refused(older_backup, stale_dest, key)
        tampered = root / "tampered.sqlite3.enc"
        blob = bytearray(backup.read_bytes())
        blob[-1] ^= 1
        tampered.write_bytes(bytes(blob))
        tampered_dest = root / "tampered-restore.sqlite3"
        tampered_rejected = _refused(tampered, tampered_dest, key)
        corrupt = root / "corrupt-payload.sqlite3.enc"
        corrupt.write_bytes(encrypt_backup(
            SQLITE_MAGIC + b"\x00" * 500, key, "corrupt.sqlite3"))
        corrupt_dest = root / "corrupt-restore.sqlite3"
        receipts_before = set(root.glob(RECEIPT_PREFIX + "*.json"))
        partial_rejected = _refused(corrupt, corrupt_dest, key) and \
            set(root.glob(RECEIPT_PREFIX + "*.json")) == receipts_before \
            and not list(root.glob(".osiris-enc-*"))
        if not (duplicate_rejected and stale_rejected
                and tampered_rejected and partial_rejected):
            raise RuntimeError("fail_closed_scenario_not_refused")

        rto_s = round(healthy_mono - failure_mono, 6)
        rpo_events = before_failure["fill_count"] - restored["fill_count"]
        rpo_time_s = round((failure_wall - backup_done_wall).total_seconds(), 6)
        if rpo_events != 1:
            raise RuntimeError("rpo_event_measurement_unexpected")

        report = {
            "schema": "osiris.local-encrypted-dr-drill.v1",
            "status": "passed",
            "commit_sha": commit,
            "scope": "single-host-temporary-sqlite-paper-ledger-encrypted-backup",
            "temporary_fixture_only": True,
            "independent_hosts_verified": False,
            "production_service_recovery_verified": False,
            "real_dr_failover_tested": False,
            "encrypted_backup_tested": True,
            "cipher": "AES-256-GCM",
            "key_id": key_fingerprint(key),
            "wrong_key_restore_rejected": True,
            "duplicate_restore_rejected_same_directory": duplicate_rejected,
            "stale_backup_restore_rejected_same_directory": stale_rejected,
            "tampered_backup_restore_rejected": tampered_rejected,
            "partial_restore_left_no_output": partial_rejected,
            "restore_guard_scope": "same_destination_directory_only",
            "plaintext_retained_in_artifacts": False,
            "live_execution": False,
            "live_trading_authorized": False,
            "broker_order_submitted": False,
            "backup_file": backup.name,
            "backup_sha256": _digest(backup),
            "backup_plaintext_sha256": backup_info["plaintext_sha256"],
            "restored_plaintext_sha256": restore_info["plaintext_sha256"],
            "fills_at_backup": at_backup["fill_count"],
            "fills_before_failure": before_failure["fill_count"],
            "fills_restored": restored["fill_count"],
            "backup_completed_at_utc": backup_done_wall.isoformat(),
            "failure_injected_at_utc": failure_wall.isoformat(),
            "rto_measured_s_local_only": rto_s,
            "rpo_measured_events_local_only": rpo_events,
            "rpo_measured_time_s_local_only": rpo_time_s,
            "rto_target_s_declared": rto_target_s,
            "rpo_target_events_declared": rpo_target_events,
            "rto_target_met_local_only": (
                None if rto_target_s is None else rto_s <= rto_target_s),
            "rpo_target_met_local_only": (
                None if rpo_target_events is None
                else rpo_events <= rpo_target_events),
            "rto_slo_certified": False,
            "rpo_slo_certified": False,
            "t18_release_gate_accepted": False,
        }
    report_path = output / "local-encrypted-dr-report.json"
    report_path.write_text(
        json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    manifest = output / "sha256-manifest.txt"
    manifest.write_text(
        "".join(f"{_digest(p)}  {p.name}\n"
                for p in sorted(output.iterdir()) if p != manifest),
        encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--key-file", type=Path, default=None)
    parser.add_argument("--rto-target-s", type=float, default=None,
                        help="pre-declared local RTO target (seconds)")
    parser.add_argument("--rpo-target-events", type=int, default=None,
                        help="pre-declared local RPO target (events)")
    args = parser.parse_args()
    try:
        key = load_key(args.key_file)
    except BackupError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    report = run(args.output_dir, key, args.rto_target_s,
                 args.rpo_target_events)
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
