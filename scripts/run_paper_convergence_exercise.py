#!/usr/bin/env python3
"""Compare paper journals after a single-host file copy.

The report is a file copy on one machine. It is not independent-node
convergence, a merge of cash or positions, or a quorum. Live trading stays
disabled. A copied database is not proved by the classifier itself; this
script is what performs the copy, and it says so.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.paper_convergence import classify_audit_replay
from osiris_api.paper_execution import (
    LIVE_EXECUTION_ENABLED,
    initialize_paper_account,
    snapshot,
    submit_paper_order,
)
from osiris_api.risk import RiskLimits

NOW = "2026-11-22T15:00:00+00:00"
FRESH = "2026-11-22T14:59:30+00:00"
SHA40 = re.compile(r"[0-9a-f]{40}")
_ENV_KEYS = (
    "OSIRIS_PAPER_EXECUTION_DB",
    "OSIRIS_INSTRUMENT_DB_PATH",
    "OSIRIS_PAPER_WRITER_TOKEN",
    "OSIRIS_PAPER_WRITER_INCARNATION",
    "OSIRIS_ENABLE_LIVE_EXECUTION",
    "OSIRIS_INSTRUMENT_FIXTURE",
)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def _commit() -> str | None:
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return output if SHA40.fullmatch(output) else None


def _limits() -> RiskLimits:
    return RiskLimits(
        max_order_notional=100_000, max_position_notional=100_000,
        max_daily_loss=100_000, max_gross_exposure=100_000,
    )


def _bind(db: Path, instruments: Path) -> None:
    if Path(str(db) + "-wal").exists() or Path(str(db) + "-shm").exists():
        raise RuntimeError("wal_sidecar_refused")
    os.environ["OSIRIS_PAPER_EXECUTION_DB"] = str(db)
    os.environ["OSIRIS_INSTRUMENT_DB_PATH"] = str(instruments)
    os.environ.pop("OSIRIS_PAPER_WRITER_TOKEN", None)
    os.environ.pop("OSIRIS_PAPER_WRITER_INCARNATION", None)
    os.environ.pop("OSIRIS_ENABLE_LIVE_EXECUTION", None)
    os.environ.pop("OSIRIS_INSTRUMENT_FIXTURE", None)


def _order(key: str) -> dict:
    return submit_paper_order(
        client_order_id=key, symbol="BTC", side="BUY", quantity="1", price="100",
        fee="0", observed_at=FRESH, now=NOW, risk_service_available=True,
        kill_switch_active=False,
    )


def _open(db: Path, instruments: Path, cash: str) -> None:
    _bind(db, instruments)
    initialize_paper_account(cash, _limits())


def exercise(root: Path) -> dict:
    """Copy one ledger, fork the books, and refuse to merge them."""
    _require(LIVE_EXECUTION_ENABLED is False, "module_live_execution_must_stay_disabled")
    original = root / "original.sqlite3"
    copied = root / "copied.sqlite3"
    other = root / "other.sqlite3"
    instruments = root / "instruments.sqlite3"
    _open(original, instruments, "100000")
    _order("shared")
    base = snapshot()
    _require(base["live_execution"] is False, "live_execution_must_stay_disabled")
    fills = base["fill_count"]
    shutil.copyfile(original, copied)
    _bind(copied, instruments)
    _order("only-on-copy")
    extended = snapshot()
    same = classify_audit_replay(base["audit"], base["audit"])
    prefix = classify_audit_replay(base["audit"], base["audit"][:1])
    extension = classify_audit_replay(base["audit"], extended["audit"])
    _bind(original, instruments)
    _require(snapshot()["fill_count"] == fills, "classification_must_not_write_the_original")
    _order("only-on-original")
    forked = snapshot()
    conflict = classify_audit_replay(forked["audit"], extended["audit"])
    _require(snapshot()["fill_count"] == forked["fill_count"], "conflict_check_must_not_write")
    _open(other, instruments, "100001")
    unrelated = classify_audit_replay(forked["audit"], snapshot()["audit"])
    broken = [dict(row) for row in base["audit"]]
    broken[-1] = {**broken[-1], "row_hash": "0" * 64}
    try:
        classify_audit_replay(base["audit"], broken)
    except ValueError as exc:
        corrupt = str(exc) == "audit_chain_corrupt"
    else:
        corrupt = False
    _require(same["disposition"] == "duplicate" and same["status"] == "converged", "identical_replay")
    _require(same["writes"] == 0 and same["applied"] is False, "duplicate_must_not_apply")
    _require(same["account_consensus_verified"] is False, "consensus_must_stay_unverified")
    _require(prefix["disposition"] == "duplicate", "stored_prefix_must_be_a_duplicate")
    _require(extension["disposition"] == "extension_refused", "extension_must_be_refused")
    _require(extension["applied"] is False, "extension_must_not_apply")
    _require(conflict["status"] == "diverged", "fork_must_diverge")
    _require(conflict["disposition"] == "conflict_refused", "fork_must_be_refused")
    _require(conflict["common_prefix"] >= 1, "fork_must_share_the_copied_prefix")
    _require(unrelated["status"] == "unrelated", "different_genesis_must_stay_unrelated")
    _require(unrelated["disposition"] == "conflict_refused", "unrelated_must_be_refused")
    _require(corrupt, "corrupt_chain_must_fail_closed")
    _require(same["independent_hosts"] is False, "comparison_must_not_claim_two_hosts")
    return {
        "schema": "osiris.paper-state-convergence-exercise.v1",
        "measurement_class": "single_host_file_copy",
        "procedure": "one_process_copied_one_sqlite_file",
        "independent_hosts": False,
        "account_consensus_verified": False,
        "copied_database_proven": False,
        "live_execution": False,
        "commit": _commit(),
        "checks": {
            "identical_replay_is_duplicate": True,
            "applied_prefix_is_duplicate": True,
            "extension_refused": True,
            "shared_prefix_divergence_refused": True,
            "unrelated_histories_refused": True,
            "corrupt_chain_rejected": True,
        },
        "blocked": [
            {
                "id": "independent_node_convergence",
                "unblock": (
                    "Two hosts that do not share a process, kernel or disk. Each "
                    "exports its paper audit chain. The classifier result, both head "
                    "hashes, both lengths, the host names and the exact commit are "
                    "retained. A copy made by this script is not that exchange."
                ),
            },
            {
                "id": "financial_state_catch_up",
                "unblock": (
                    "A reviewed rule for which cash, position and order history wins, "
                    "then an independent-host drill of that rule. This exercise "
                    "refuses to append the other chain. account_consensus_verified "
                    "stays false."
                ),
            },
            {
                "id": "quorum_repair",
                "unblock": (
                    "A reviewed consensus design. Comparing two hash chains does not "
                    "repair a fork and does not count votes."
                ),
            },
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    previous = {key: os.environ.get(key) for key in _ENV_KEYS}
    try:
        with tempfile.TemporaryDirectory() as directory:
            report = exercise(Path(directory))
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
