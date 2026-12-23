"""Synthetic (legacy) ledger must share the canonical paper clock rules.

Regression: canonical submit/fill/authorize/depth all halt on a degraded
host clock and stamp from the unified server clock, but durable-ledger
synthetic fills consulted no clock health at all and let SQLite's
``CURRENT_TIMESTAMP`` stamp the retained history. A degraded or
regressed clock therefore kept writing synthetic history that the
canonical ledger would have refused. PAPER-ONLY: nothing here
authorizes live trading.
"""
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from osiris_api import durable_paper_ledger as ledger
from osiris_api.control_plane import clock as clock_module
from osiris_api.control_plane.clock import (
    TrustedClock,
    install_clock_health,
    install_runtime_clock,
    labelled_process_clock,
)

DEGRADED = {
    "status": "degraded", "reason": "sync_unknown", "clock_source_id": "unknown",
    "offset_ms": None, "uncertainty_ms": None, "orders_fail_closed": True,
    "live_trading_authorized": False, "network_probe": False,
}


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", str(tmp_path / "ledger.sqlite3"))
    # The legacy ledger is frozen while the canonical one is configured;
    # isolate from any execution DB leaked by an earlier suite.
    monkeypatch.delenv("OSIRIS_PAPER_EXECUTION_DB", raising=False)
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    ledger.initialize_account("1000")
    return tmp_path


def test_degraded_clock_blocks_synthetic_fill_until_recovery(db):
    assert ledger.synthetic_fill("before", "BTC", "BUY", "1", "100")["status"] \
        == "synthetic_fill"

    install_clock_health(DEGRADED)
    with pytest.raises(ValueError, match="^clock_degraded$"):
        ledger.synthetic_fill("during", "BTC", "BUY", "1", "100")
    # Even an idempotent replay is refused while the clock is degraded,
    # matching the kill-switch reading on this ledger.
    with pytest.raises(ValueError, match="^clock_degraded$"):
        ledger.synthetic_fill("before", "BTC", "BUY", "1", "100")
    state = ledger.snapshot()
    assert state["fill_count"] == 1
    assert state["cash"] == "900"

    # The rejection is not terminal: the same key fills once healthy.
    install_clock_health(labelled_process_clock(source_id="osiris.test-health"))
    assert ledger.synthetic_fill("during", "BTC", "BUY", "1", "100")["status"] \
        == "synthetic_fill"
    assert ledger.snapshot()["cash"] == "800"


def test_unreadable_clock_health_fails_closed(db, monkeypatch):
    def _boom():
        raise RuntimeError("clock health unreadable")

    monkeypatch.setattr(clock_module, "current_clock_health", _boom)
    with pytest.raises(ValueError, match="^clock_degraded$"):
        ledger.synthetic_fill("k1", "BTC", "BUY", "1", "100")
    assert ledger.snapshot()["fill_count"] == 0
    assert ledger.snapshot()["cash"] == "1000"


def test_fill_stamp_comes_from_unified_server_clock(db):
    fixed = datetime(2026, 11, 11, 16, 0, 0, tzinfo=UTC)
    install_runtime_clock(TrustedClock(lambda: fixed))
    assert ledger.synthetic_fill("k1", "BTC", "BUY", "1", "100")["status"] \
        == "synthetic_fill"
    recent = ledger.snapshot()["recent_fills"]
    assert recent[0]["created_at"] == "2026-11-11T16:00:00Z"


def test_regressed_server_clock_fails_closed(db):
    later = datetime(2026, 11, 11, 16, 0, 0, tzinfo=UTC)
    install_runtime_clock(TrustedClock(lambda: later))
    assert ledger.synthetic_fill("k1", "BTC", "BUY", "1", "100")["status"] \
        == "synthetic_fill"

    earlier = datetime(2026, 11, 11, 15, 59, 59, tzinfo=UTC)
    install_runtime_clock(TrustedClock(lambda: earlier))
    with pytest.raises(ValueError, match="^clock_regression$"):
        ledger.synthetic_fill("k2", "BTC", "BUY", "1", "100")
    state = ledger.snapshot()
    assert state["fill_count"] == 1
    assert state["cash"] == "900"

    # The same instant is not a regression: equal stamps still fill.
    install_runtime_clock(TrustedClock(lambda: later))
    assert ledger.synthetic_fill("k2", "BTC", "BUY", "1", "100")["status"] \
        == "synthetic_fill"
    assert ledger.snapshot()["fill_count"] == 2


def test_api_rejects_caller_supplied_clock(db, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENABLE_SYNTHETIC_FILLS", "1")
    for field in ("now", "received_at", "server_receive_time"):
        with pytest.raises(HTTPException) as excinfo:
            ledger.api_synthetic_fill({
                "key": "k1", "symbol": "BTC", "side": "BUY",
                "quantity": "1", "price": "100",
                field: "2026-11-11T16:00:00+00:00",
            })
        assert excinfo.value.status_code == 422
        assert excinfo.value.detail == "caller_clock_rejected"
    assert ledger.snapshot()["fill_count"] == 0

    filled = ledger.api_synthetic_fill({
        "key": "k1", "symbol": "BTC", "side": "BUY",
        "quantity": "1", "price": "100",
    })
    assert filled["status"] == "synthetic_fill"
