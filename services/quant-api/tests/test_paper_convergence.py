"""Paper audit chains can be compared. They are not merged.

The exercise copies one SQLite file on this host. It is not an independent
node and it does not decide a cash balance.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from osiris_api.paper_convergence import classify_audit_replay, verify_audit_chain
from osiris_api.paper_execution import (
    LIVE_EXECUTION_ENABLED,
    initialize_paper_account,
    snapshot,
    submit_paper_order,
)
from osiris_api.risk import RiskLimits

NOW = "2026-11-22T15:00:00+00:00"
FRESH = "2026-11-22T14:59:30+00:00"
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_PAPER_WRITER_TOKEN", raising=False)
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    initialize_paper_account("100000", RiskLimits(
        max_order_notional=100_000, max_position_notional=100_000,
        max_daily_loss=100_000, max_gross_exposure=100_000,
    ))
    return tmp_path


def _order(key: str):
    return submit_paper_order(
        client_order_id=key, symbol="BTC", side="BUY", quantity="1", price="100",
        fee="0", observed_at=FRESH, now=NOW, risk_service_available=True,
        kill_switch_active=False,
    )


def _use(monkeypatch, path: Path):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))


def test_live_execution_stays_disabled():
    assert LIVE_EXECUTION_ENABLED is False


def test_identical_chain_and_stored_prefix_are_duplicates(book):
    _order("one")
    audit = snapshot()["audit"]
    same = classify_audit_replay(audit, audit)
    prefix = classify_audit_replay(audit, audit[:1])
    assert same["status"] == "converged"
    assert same["disposition"] == "duplicate"
    assert same["writes"] == 0 and same["applied"] is False
    assert same["account_consensus_verified"] is False
    assert same["live_execution"] is False
    assert same["independent_hosts"] is False
    assert prefix["disposition"] == "duplicate"
    assert prefix["status"] == "local_extends_remote"
    assert verify_audit_chain(audit) == audit[-1]["row_hash"]


def test_extension_and_fork_are_refused_without_writes(book, tmp_path, monkeypatch):
    _order("shared")
    copied = tmp_path / "copied.sqlite3"
    shutil.copyfile(tmp_path / "paper.sqlite3", copied)
    _use(monkeypatch, copied)
    _order("copy-only")
    extended = snapshot()["audit"]
    _use(monkeypatch, tmp_path / "paper.sqlite3")
    before = snapshot()
    extension = classify_audit_replay(before["audit"], extended)
    assert extension["disposition"] == "extension_refused"
    assert extension["applied"] is False
    assert snapshot()["fill_count"] == before["fill_count"]
    _order("original-only")
    forked = snapshot()
    conflict = classify_audit_replay(forked["audit"], extended)
    assert conflict["status"] == "diverged"
    assert conflict["disposition"] == "conflict_refused"
    assert conflict["common_prefix"] >= 1
    assert conflict["diverged_at"] == conflict["common_prefix"] + 1
    assert snapshot()["fill_count"] == forked["fill_count"]
    assert snapshot()["cash"] == forked["cash"]


def test_distinct_genesis_is_unrelated(book, tmp_path, monkeypatch):
    local = snapshot()["audit"]
    _use(monkeypatch, tmp_path / "other.sqlite3")
    initialize_paper_account("100001", RiskLimits(
        max_order_notional=100_000, max_position_notional=100_000,
        max_daily_loss=100_000, max_gross_exposure=100_000,
    ))
    other = snapshot()["audit"]
    report = classify_audit_replay(local, other)
    assert report["status"] == "unrelated"
    assert report["disposition"] == "conflict_refused"
    assert report["common_prefix"] == 0
    assert report["applied"] is False


def test_corrupt_gap_and_oversize_chains_fail_closed(book):
    _order("one")
    audit = snapshot()["audit"]
    broken = [dict(row) for row in audit]
    broken[-1] = {**broken[-1], "row_hash": "0" * 64}
    with pytest.raises(ValueError, match="audit_chain_corrupt"):
        classify_audit_replay(audit, broken)
    gapped = [dict(row) for row in audit]
    gapped[0] = {**gapped[0], "seq": 2}
    with pytest.raises(ValueError, match="audit_chain_corrupt"):
        verify_audit_chain(gapped)
    with pytest.raises(ValueError, match="audit_chain_corrupt"):
        verify_audit_chain([{**audit[0], "seq": True}])
    with pytest.raises(ValueError, match="invalid_audit_chain"):
        verify_audit_chain([{"seq": 1}])
    with pytest.raises(ValueError, match="audit_chain_too_large"):
        verify_audit_chain([{}] * 200_001)
    assert snapshot()["audit"] == audit


def test_convergence_exercise_is_a_single_host_file_copy(tmp_path):
    output = tmp_path / "report.json"
    script = ROOT / "scripts" / "run_paper_convergence_exercise.py"
    completed = subprocess.run(
        [sys.executable, str(script), "--output", str(output)],
        check=False, capture_output=True, text=True, timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["schema"] == "osiris.paper-state-convergence-exercise.v1"
    assert report["measurement_class"] == "single_host_file_copy"
    assert report["independent_hosts"] is False
    assert report["account_consensus_verified"] is False
    assert report["copied_database_proven"] is False
    assert report["live_execution"] is False
    assert report["checks"]["identical_replay_is_duplicate"] is True
    assert report["checks"]["extension_refused"] is True
    assert report["checks"]["shared_prefix_divergence_refused"] is True
    assert report["checks"]["corrupt_chain_rejected"] is True
    assert {item["id"] for item in report["blocked"]} == {
        "independent_node_convergence",
        "financial_state_catch_up",
        "quorum_repair",
    }
    assert all(item["unblock"] for item in report["blocked"])
