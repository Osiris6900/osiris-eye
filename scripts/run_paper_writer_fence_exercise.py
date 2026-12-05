#!/usr/bin/env python3
"""Single-host process exercise for the paper writer incarnation fence.

The report is a simulation on one machine. It is not independent-host
failover evidence, a quorum, or detection of a copied database. Live trading
stays disabled.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.paper_authority import paper_writer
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


def _order(key: str) -> dict:
    return submit_paper_order(
        client_order_id=key, symbol="BTC", side="BUY", quantity="1", price="100",
        fee="0", observed_at=FRESH, now=NOW, risk_service_available=True,
        kill_switch_active=False,
    )


def _bind(db: Path, instruments: Path) -> None:
    os.environ["OSIRIS_PAPER_EXECUTION_DB"] = str(db)
    os.environ["OSIRIS_INSTRUMENT_DB_PATH"] = str(instruments)
    os.environ.pop("OSIRIS_PAPER_WRITER_TOKEN", None)
    os.environ.pop("OSIRIS_PAPER_WRITER_INCARNATION", None)
    os.environ.pop("OSIRIS_ENABLE_LIVE_EXECUTION", None)
    os.environ.pop("OSIRIS_INSTRUMENT_FIXTURE", None)


def _foreign_process_rejected(db: Path, instruments: Path) -> bool:
    child = r"""
import os, sys
os.environ["OSIRIS_PAPER_EXECUTION_DB"] = sys.argv[1]
os.environ["OSIRIS_INSTRUMENT_DB_PATH"] = sys.argv[2]
os.environ["OSIRIS_PAPER_WRITER_TOKEN"] = "alpha"
os.environ["OSIRIS_PAPER_WRITER_INCARNATION"] = "inc-b"
from osiris_api.paper_execution import submit_paper_order
try:
    submit_paper_order(
        client_order_id="child", symbol="BTC", side="BUY", quantity="1", price="100",
        fee="0", observed_at=sys.argv[3], now=sys.argv[4], risk_service_available=True,
        kill_switch_active=False,
    )
except ValueError as exc:
    if str(exc) != "split_brain_rejected":
        raise
    raise SystemExit(0)
raise SystemExit(2)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "services/quant-api/src")
    env["OSIRIS_PAPER_WRITER_TOKEN"] = "alpha"
    env["OSIRIS_PAPER_WRITER_INCARNATION"] = "inc-b"
    completed = subprocess.run(
        [sys.executable, "-c", child, str(db), str(instruments), FRESH, NOW],
        check=False, capture_output=True, text=True, env=env, timeout=30,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr or "foreign_incarnation_process_failed")
    return True


def _live_rejection(root: Path) -> dict:
    db = root / "live.sqlite3"
    instruments = root / "live-instruments.sqlite3"
    _bind(db, instruments)
    with paper_writer("alpha", incarnation="inc-a", clock=lambda: time.time()):
        initialize_paper_account("100000", _limits())
        first = _order("parent")
    _require(first["status"] == "filled", "parent_order_must_fill")
    _require(first["live_execution"] is False, "live_execution_must_stay_disabled")
    before = snapshot()
    authority = before["authority"]
    _require(authority["incarnation_fenced"] is True, "incarnation_must_be_fenced")
    _require(authority["epoch"] == 1, "first_epoch_must_be_one")
    _require(
        authority["incarnation_fingerprint"] == hashlib.sha256(b"inc-a").hexdigest()[:16],
        "fingerprint_must_hide_the_incarnation",
    )
    _require("inc-a" not in json.dumps(authority), "raw_incarnation_must_stay_out_of_the_snapshot")
    _require(_foreign_process_rejected(db, instruments), "foreign_process_must_be_rejected")
    after = snapshot()
    _require(after == before, "rejected_process_must_not_change_the_book")
    return {"foreign_incarnation_rejected": True, "book_unchanged": True}


def _expiry_failover(root: Path) -> dict:
    db = root / "expiry.sqlite3"
    instruments = root / "expiry-instruments.sqlite3"
    _bind(db, instruments)
    clock = [1_700_000_000.0]
    with paper_writer("alpha", incarnation="inc-a", clock=lambda: clock[0]):
        initialize_paper_account("100000", _limits())
        _order("first")
    clock[0] += 31
    with paper_writer("alpha", incarnation="inc-b", clock=lambda: clock[0]):
        second = _order("second")
    _require(second["status"] == "filled", "next_incarnation_must_commit_after_expiry")
    _require(snapshot()["authority"]["epoch"] == 2, "failover_must_advance_the_epoch")
    _require(
        snapshot()["authority"]["incarnation_fingerprint"]
        == hashlib.sha256(b"inc-b").hexdigest()[:16],
        "failover_fingerprint_must_follow_the_new_incarnation",
    )
    try:
        with paper_writer("alpha", incarnation="inc-a", clock=lambda: clock[0]):
            _order("old-incarnation")
    except ValueError as exc:
        fenced = str(exc) == "split_brain_rejected"
    else:
        fenced = False
    _require(fenced, "previous_incarnation_must_stay_fenced")
    _require(snapshot()["fill_count"] == 2, "fenced_incarnation_must_not_add_a_fill")
    _require(snapshot()["authority"]["epoch"] == 2, "failed_write_must_keep_the_new_epoch")
    _require(snapshot()["live_execution"] is False, "live_execution_must_stay_disabled")
    return {"previous_incarnation_fenced_after_expiry": True, "epoch_after_failover": 2}


def exercise(root: Path) -> dict:
    """Run both phases. Raises instead of returning a passing report on failure."""
    _require(LIVE_EXECUTION_ENABLED is False, "module_live_execution_must_stay_disabled")
    live = _live_rejection(root)
    expiry = _expiry_failover(root)
    return {
        "schema": "osiris.paper-writer-fence-exercise.v1",
        "measurement_class": "single_host_process_simulation",
        "independent_hosts": False,
        "quorum": False,
        "copied_database_detected": False,
        "live_execution": False,
        "commit": _commit(),
        "checks": {**live, **expiry},
        "blocked": [
            {
                "id": "independent_host_partition_failover",
                "unblock": (
                    "Two hosts that do not share a process, kernel or clock; one paper "
                    "database both can open; distinct writer tokens or incarnations; a "
                    "partition lasting past the 30 second lease; a survivor commit; and "
                    "a returning writer that fails with split_brain_rejected. Retain "
                    "host names, times and the exact commit."
                ),
            },
            {
                "id": "quorum",
                "unblock": (
                    "A reviewed consensus design and a multi-host drill. This lease "
                    "is not Raft and does not count votes."
                ),
            },
            {
                "id": "copied_database_same_token",
                "unblock": (
                    "Compare the two ledger files, or add a witness that is not stored "
                    "inside the copied file. This exercise does not open a second copy."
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
