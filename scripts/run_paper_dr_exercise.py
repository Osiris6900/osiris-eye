#!/usr/bin/env python3
"""Isolated real SQLite backup/restore drill for the OSIRIS paper ledger.

This deliberately exercises only a throwaway fixture on one CI runner.
One fill is acknowledged after the backup and is missing at restore, so
the report carries a measured local RTO/RPO rather than implying zero
data loss; the lost intent is then reapplied once and its retry proven
idempotent. It is not a production DR or independent-host failover test,
and it is never evidence of live broker execution or a T18 signoff.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time

from osiris_api.paper_execution import (
    initialize_paper_account,
    reconcile,
    recover,
    snapshot,
    submit_paper_order,
)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_sqlite(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("sqlite_file_missing_or_empty")
    with sqlite3.connect(str(path)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("sqlite_integrity_failed")


def assert_paper_only(payload: dict) -> None:
    if payload.get("live_execution") is not False:
        raise RuntimeError("live_execution_not_disabled")
    if payload.get("broker_order_submitted") is not False:
        raise RuntimeError("broker_order_submission_not_disabled")


ROOT = Path(__file__).resolve().parents[1]


def run(output: Path) -> dict:
    from osiris_api.control_plane.clock import use_labelled_process_clock

    use_labelled_process_clock()
    if os.getenv("OSIRIS_ENABLE_LIVE_EXECUTION"):
        raise RuntimeError("live_execution_environment_refused")
    # A reused or in-checkout directory could smuggle stale/foreign files
    # into the retained artifact and its manifest; refuse both, matching
    # the service-level exercise. The caller picks a fresh directory.
    if output.is_symlink() or output.resolve().is_relative_to(ROOT):
        raise RuntimeError("evidence_must_be_outside_checkout")
    if output.exists() and any(output.iterdir()):
        raise RuntimeError("output_directory_not_empty")
    output.mkdir(parents=True, exist_ok=True)
    original_db = os.environ.get("OSIRIS_PAPER_EXECUTION_DB")
    try:
        return _run(output)
    finally:
        if original_db is None:
            os.environ.pop("OSIRIS_PAPER_EXECUTION_DB", None)
        else:
            os.environ["OSIRIS_PAPER_EXECUTION_DB"] = original_db


def _run(output: Path) -> dict:
    now = datetime.now(timezone.utc)
    observed = (now - timedelta(seconds=10)).isoformat()
    timestamp = now.isoformat()
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise RuntimeError("exact_git_commit_required") from exc
    if len(commit) != 40 or any(ch not in "0123456789abcdef" for ch in commit):
        raise RuntimeError("invalid_git_commit")

    with tempfile.TemporaryDirectory(prefix="osiris-paper-dr-") as tmp:
        root = Path(tmp)
        primary = root / "primary.sqlite3"
        backup = output / "local-paper-backup.sqlite3"
        restored_copy = output / "local-paper-restored.sqlite3"
        standby = root / "standby.sqlite3"

        # Always isolate the exercise from any operator database.
        os.environ["OSIRIS_PAPER_EXECUTION_DB"] = str(primary)
        initialize_paper_account("1000")
        initial_fill = submit_paper_order(
            client_order_id="local-dr-fixture-1",
            symbol="BTC", side="BUY", quantity="1", price="100",
            fee="1", observed_at=observed, now=timestamp,
        )
        assert_paper_only(initial_fill)
        if initial_fill.get("status") != "filled":
            raise RuntimeError("fixture_order_not_filled")
        before = snapshot()
        assert_paper_only(before)
        if before["fill_count"] != 1 or not reconcile()["passed"]:
            raise RuntimeError("fixture_ledger_not_reconciled")

        # SQLite's online backup API captures a consistent database image.
        with sqlite3.connect(str(primary)) as original, sqlite3.connect(str(backup)) as dest:
            original.backup(dest)
        verify_sqlite(backup)
        backup_digest = digest(backup)
        backup_completed = time.monotonic()

        # Acknowledge one more fill after the backup. It is deliberately
        # outside the recovery point, so the drill measures a real local
        # RPO (one acknowledged fill missing at restore) instead of
        # implying zero data loss.
        lost_order = {
            "client_order_id": "local-dr-post-backup-1",
            "symbol": "BTC", "side": "BUY", "quantity": "1", "price": "100",
            "fee": "0", "observed_at": observed, "now": timestamp,
        }
        lost_fill = submit_paper_order(**lost_order)
        assert_paper_only(lost_fill)
        if lost_fill.get("status") != "filled":
            raise RuntimeError("post_backup_order_not_filled")
        acknowledged = snapshot()
        assert_paper_only(acknowledged)
        if acknowledged["fill_count"] != before["fill_count"] + 1:
            raise RuntimeError("post_backup_acknowledged_fill_missing")
        last_acknowledged = time.monotonic()

        # Destroy the throwaway primary DB, restore from backup and
        # reopen the real paper-ledger module (not a mock implementation).
        failure_at = time.monotonic()
        primary.unlink()
        restore_started = time.monotonic()
        shutil.copyfile(backup, primary)
        verify_sqlite(primary)
        recovery = recover()
        restored = snapshot()
        assert_paper_only(restored)
        if recovery.get("audit_ok") is not True or not reconcile()["passed"]:
            raise RuntimeError("restored_ledger_not_reconciled")
        if before != restored:
            raise RuntimeError("restored_ledger_mismatch")
        missing_fills = acknowledged["fill_count"] - restored["fill_count"]
        if missing_fills != 1:
            raise RuntimeError("post_backup_loss_not_measured")
        recovered_at = time.monotonic()
        restore_ms = round((recovered_at - restore_started) * 1000, 3)
        rto_ms = round((recovered_at - failure_at) * 1000, 3)
        recovery_point_age_ms = round((failure_at - backup_completed) * 1000, 3)
        lost_ack_age_ms = round((failure_at - last_acknowledged) * 1000, 3)
        shutil.copyfile(primary, restored_copy)
        if digest(restored_copy) != backup_digest:
            raise RuntimeError("restored_bytes_do_not_match_backup")

        # Reapply the lost intent once under its stable client order ID on
        # the restored primary, then prove its retry is an idempotent
        # replay that changes no financial state.
        reapplied = submit_paper_order(**lost_order)
        assert_paper_only(reapplied)
        resumed = snapshot()
        assert_paper_only(resumed)
        if reapplied.get("status") != "filled" or not reconcile()["passed"]:
            raise RuntimeError("lost_intent_not_resumed")
        for field in ("fill_count", "cash", "positions"):
            if resumed.get(field) != acknowledged.get(field):
                raise RuntimeError("resumed_state_does_not_match_acknowledged")
        replay = submit_paper_order(**lost_order)
        assert_paper_only(replay)
        replayed = snapshot()
        if replay.get("status") != "idempotent_replay" or any(
            replayed.get(field) != resumed.get(field)
            for field in ("fill_count", "cash", "positions", "orders")
        ):
            raise RuntimeError("resumed_intent_replay_not_idempotent")

        # Simulate switching this *same runner* to a standby database path.
        # This is not independent-host, remote-service or production failover.
        shutil.copyfile(backup, standby)
        switched_at = time.monotonic()
        os.environ["OSIRIS_PAPER_EXECUTION_DB"] = str(standby)
        standby_recovery = recover()
        standby_before = snapshot()
        if standby_recovery.get("audit_ok") is not True or standby_before != before:
            raise RuntimeError("standby_recovery_mismatch")
        assert_paper_only(standby_before)
        second = submit_paper_order(
            client_order_id="local-dr-fixture-2",
            symbol="BTC", side="BUY", quantity="1", price="100",
            fee="0", observed_at=observed, now=timestamp,
        )
        assert_paper_only(second)
        after = snapshot()
        assert_paper_only(after)
        if second.get("status") != "filled" or after["fill_count"] != 2:
            raise RuntimeError("standby_paper_continuation_failed")
        if not reconcile()["passed"]:
            raise RuntimeError("standby_ledger_not_reconciled")
        failover_ms = round((time.monotonic() - switched_at) * 1000, 3)

        # Confirm the resumed primary remained unchanged by the standby drill.
        os.environ["OSIRIS_PAPER_EXECUTION_DB"] = str(primary)
        primary_after = snapshot()
        if any(
            primary_after.get(field) != resumed.get(field)
            for field in ("fill_count", "cash", "positions", "orders")
        ) or not reconcile()["passed"]:
            raise RuntimeError("source_ledger_modified_by_standby")

        report = {
            "schema": "osiris.local-paper-ledger-dr.v1",
            "status": "passed",
            "commit_sha": commit,
            "github_run_url": (
                "https://github.com/Osiris6900/osiris-eye/actions/runs/"
                + os.environ["GITHUB_RUN_ID"]
                if os.environ.get("GITHUB_RUN_ID") else None
            ),
            "scope": "single-runner-temporary-sqlite-paper-ledger",
            "temporary_fixture_only": True,
            "independent_hosts_verified": False,
            "production_service_recovery_verified": False,
            "actual_backup_restore_tested": True,
            "same_runner_standby_switch_tested": True,
            "real_dr_failover_tested": False,
            "live_execution": False,
            "broker_order_submitted": False,
            "backup_sha256": backup_digest,
            "restored_sha256": digest(restored_copy),
            "backup_file": backup.name,
            "restored_file": restored_copy.name,
            "initial_fill_count": before["fill_count"],
            "restored_fill_count": restored["fill_count"],
            "acknowledged_fill_count_before_failure": acknowledged["fill_count"],
            "post_backup_acknowledged_fills_missing_at_restore": missing_fills,
            "lost_intent_reapplied_once": True,
            "resumed_intent_replay_verified": True,
            "standby_fill_count_after_resume": after["fill_count"],
            "audit_event_count": len(before["audit"]),
            "restore_elapsed_ms_local_only": restore_ms,
            "measured_rto_ms_local_only": rto_ms,
            "recovery_point_age_at_failure_ms_local_only": recovery_point_age_ms,
            "latest_lost_ack_age_at_failure_ms_local_only": lost_ack_age_ms,
            "switch_elapsed_ms_local_only": failover_ms,
            "rto_slo_certified": False,
            "rpo_slo_certified": False,
            "t18_release_gate_accepted": False,
        }
    path = output / "local-paper-recovery-report.json"
    path.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    manifest = output / "sha256-manifest.txt"
    manifest.write_text(
        "".join(f"{digest(p)}  {p.name}\n" for p in sorted(output.iterdir()) if p != manifest),
        encoding="utf-8",
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    report = run(args.output_dir)
    print(json.dumps({k: v for k, v in report.items() if k not in ("backup_sha256", "restored_sha256")}, sort_keys=True))


if __name__ == "__main__":
    main()
