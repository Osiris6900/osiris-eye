"""Same writer token, different incarnation, cannot commit over a live lease.

An empty incarnation keeps the previous shared-owner behavior. A copied
database is not opened here. The exercise script is one host.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.paper_authority import authority_view, hold_paper_authority, paper_writer
from osiris_api.paper_execution import (
    LIVE_EXECUTION_ENABLED,
    initialize_paper_account,
    snapshot,
    submit_paper_order,
)
from osiris_api.risk import RiskLimits

NOW = "2026-11-22T15:00:00+00:00"
FRESH = "2026-11-22T14:59:30+00:00"
CLOCK = [1_700_000_000.0]
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_PAPER_WRITER_TOKEN", raising=False)
    monkeypatch.delenv("OSIRIS_PAPER_WRITER_INCARNATION", raising=False)
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    CLOCK[0] = 1_700_000_000.0
    with paper_writer("alpha", clock=lambda: CLOCK[0], incarnation="inc-a"):
        initialize_paper_account("100000", RiskLimits(
            max_order_notional=100_000, max_position_notional=100_000,
            max_daily_loss=100_000, max_gross_exposure=100_000,
        ))
    return tmp_path


def _order(key="order-1"):
    return submit_paper_order(
        client_order_id=key, symbol="BTC", side="BUY", quantity="1", price="100",
        fee="0", observed_at=FRESH, now=NOW, risk_service_available=True,
        kill_switch_active=False,
    )


def test_live_execution_stays_disabled():
    assert LIVE_EXECUTION_ENABLED is False


def test_same_incarnation_renews_without_a_new_epoch(book):
    with paper_writer("alpha", clock=lambda: CLOCK[0], incarnation="inc-a"):
        _order("one")
        first_expiry = snapshot()["authority"]["expires_at"]
        CLOCK[0] += 10
        _order("two")
    authority = snapshot()["authority"]
    assert authority["epoch"] == 1
    assert authority["incarnation_fenced"] is True
    assert authority["incarnation_fingerprint"] == hashlib.sha256(b"inc-a").hexdigest()[:16]
    assert "inc-a" not in json.dumps(authority)
    assert authority["expires_at"] == CLOCK[0] + 30
    assert authority["expires_at"] > first_expiry
    assert authority["live_execution"] is False


def test_same_token_different_incarnation_changes_nothing(book):
    with paper_writer("alpha", clock=lambda: CLOCK[0], incarnation="inc-a"):
        assert _order("kept")["status"] == "filled"
    before = snapshot()
    with paper_writer("alpha", clock=lambda: CLOCK[0], incarnation="inc-b"):
        with pytest.raises(ValueError, match="split_brain_rejected"):
            _order("rejected")
    with paper_writer("beta", clock=lambda: CLOCK[0], incarnation="inc-a"):
        with pytest.raises(ValueError, match="split_brain_rejected"):
            _order("other-owner")
    assert snapshot() == before


def test_expired_incarnation_takes_the_next_epoch(book):
    with paper_writer("alpha", clock=lambda: CLOCK[0], incarnation="inc-a"):
        _order("first")
    CLOCK[0] += 31
    with paper_writer("alpha", clock=lambda: CLOCK[0], incarnation="inc-b"):
        assert _order("second")["status"] == "filled"
    authority = snapshot()["authority"]
    assert authority["epoch"] == 2
    assert authority["incarnation_fingerprint"] == hashlib.sha256(b"inc-b").hexdigest()[:16]
    with paper_writer("alpha", clock=lambda: CLOCK[0], incarnation="inc-a"):
        with pytest.raises(ValueError, match="split_brain_rejected"):
            _order("old")
    assert snapshot()["fill_count"] == 2
    assert snapshot()["authority"]["epoch"] == 2


def test_invalid_incarnation_fails_closed(book, monkeypatch):
    before = snapshot()
    with pytest.raises(ValueError, match="invalid_writer_incarnation"):
        with paper_writer("alpha", incarnation="bad token"):
            _order("nope")
    monkeypatch.setenv("OSIRIS_PAPER_WRITER_INCARNATION", "bad token")
    with paper_writer("alpha", clock=lambda: CLOCK[0]):
        with pytest.raises(ValueError, match="invalid_writer_incarnation"):
            _order("nope")
    assert snapshot() == before


def test_legacy_authority_row_rejects_a_new_incarnation(tmp_path):
    path = tmp_path / "authority.sqlite3"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("""CREATE TABLE paper_exec_authority (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        owner TEXT NOT NULL, epoch INTEGER NOT NULL,
        expires_at REAL NOT NULL, observed_at REAL NOT NULL)""")
    conn.execute(
        "INSERT INTO paper_exec_authority VALUES (1, 'alpha', 3, ?, ?)",
        (1_700_000_030.0, 1_700_000_000.0),
    )
    legacy = authority_view(conn)
    assert legacy["established"] is True
    assert legacy["epoch"] == 3
    assert legacy["incarnation_fenced"] is False
    assert "incarnation_fingerprint" not in legacy
    with paper_writer("alpha", clock=lambda: 1_700_000_000.0, incarnation=""):
        assert hold_paper_authority(conn) == 3
    renewed = conn.execute(
        "SELECT epoch, incarnation FROM paper_exec_authority WHERE id=1"
    ).fetchone()
    assert renewed == (3, "")
    with paper_writer("alpha", clock=lambda: 1_700_000_000.0, incarnation="inc-a"):
        with pytest.raises(ValueError, match="split_brain_rejected"):
            hold_paper_authority(conn)
    assert conn.execute(
        "SELECT epoch, incarnation FROM paper_exec_authority WHERE id=1"
    ).fetchone() == (3, "")
    conn.close()


def test_http_body_cannot_choose_the_incarnation(book, monkeypatch):
    from datetime import datetime

    from osiris_api.control_plane.clock import TrustedClock, install_runtime_clock

    install_runtime_clock(TrustedClock(lambda: datetime.fromisoformat(NOW), source_id="osiris.test"))
    monkeypatch.setenv("OSIRIS_PAPER_WRITER_TOKEN", "alpha")
    monkeypatch.setenv("OSIRIS_PAPER_WRITER_INCARNATION", "inc-a")
    response = TestClient(app).post("/paper/execution/orders", json={
        "client_order_id": "http-1", "symbol": "BTC", "side": "BUY",
        "quantity": "1", "price": "100", "fee": "0",
        "observed_at": FRESH, "writer": "beta", "incarnation": "inc-b",
        "risk_service_available": True, "kill_switch_active": False,
    })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "filled"
    assert body["live_execution"] is False
    authority = snapshot()["authority"]
    assert authority["incarnation_fingerprint"] == hashlib.sha256(b"inc-a").hexdigest()[:16]
    assert "inc-b" not in json.dumps(authority)
    assert "inc-a" not in json.dumps(authority)


def test_fence_exercise_is_labelled_single_host(tmp_path):
    output = tmp_path / "report.json"
    script = ROOT / "scripts" / "run_paper_writer_fence_exercise.py"
    completed = subprocess.run(
        [sys.executable, str(script), "--output", str(output)],
        check=False, capture_output=True, text=True, timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["schema"] == "osiris.paper-writer-fence-exercise.v1"
    assert report["measurement_class"] == "single_host_process_simulation"
    assert report["independent_hosts"] is False
    assert report["quorum"] is False
    assert report["copied_database_detected"] is False
    assert report["live_execution"] is False
    assert report["checks"]["foreign_incarnation_rejected"] is True
    assert report["checks"]["previous_incarnation_fenced_after_expiry"] is True
    assert report["checks"]["epoch_after_failover"] == 2
    assert {item["id"] for item in report["blocked"]} == {
        "independent_host_partition_failover",
        "quorum",
        "copied_database_same_token",
    }
    assert all(item["unblock"] for item in report["blocked"])
