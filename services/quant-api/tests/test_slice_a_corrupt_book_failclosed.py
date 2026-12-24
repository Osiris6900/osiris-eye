"""Corrupt stored paper-book values fail closed, never escape as errors.

``_reconcile_breaks`` is the choke point for the order integrity gate and
the collateral/counterparty/asset-exposure/stress/surveillance/
attribution/strategy-P&L reports.  A non-numeric cash balance or a
NaN/Infinity mark used to raise ``InvalidOperation``/``OverflowError``
out of every one of those callers (a 500, and an unhandled exception on
the submit path) instead of the fail-closed ``reconciliation_break``
those callers already implement.  Paper-only throughout.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from osiris_api.paper_asset_exposure import paper_asset_exposure
from osiris_api.paper_attribution import paper_book_attribution
from osiris_api.paper_collateral import paper_collateral
from osiris_api.paper_counterparty import paper_counterparty_exposure
from osiris_api.paper_execution import (
    initialize_paper_account,
    mark_to_market,
    reconcile,
    reconciliation_report,
    submit_paper_order,
)
from osiris_api.paper_strategy_pnl import paper_strategy_pnl
from osiris_api.paper_stress import stress_paper_book
from osiris_api.paper_surveillance import review_paper_journal
from osiris_api.risk import RiskLimits

NOW = "2026-11-23T15:00:00+00:00"
FRESH = "2026-11-23T14:59:30+00:00"
LIMITS = RiskLimits(
    max_order_notional=100_000, max_position_notional=100_000,
    max_daily_loss=100_000, max_gross_exposure=100_000,
)


@pytest.fixture
def book(tmp_path, monkeypatch):
    path = tmp_path / "paper.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control-rbac.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(
        {"analyst": "fixture-analyst-token-rbac41"}))
    from osiris_api.control_plane.database import Database
    Database(str(tmp_path / "control-rbac.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    initialize_paper_account("100000", LIMITS)
    assert submit_paper_order(
        client_order_id="buy", symbol="BTC", side="BUY", quantity="1",
        price="100", fee="0", observed_at=FRESH, now=NOW,
        risk_service_available=True, kill_switch_active=False,
    )["status"] == "filled"
    mark_to_market({"BTC": "110"}, observed_at=FRESH, now=NOW)
    return path


def _reports():
    return {
        "collateral": lambda: paper_collateral(NOW),
        "counterparty": lambda: paper_counterparty_exposure(NOW),
        "asset": lambda: paper_asset_exposure(NOW),
        "stress": lambda: stress_paper_book(NOW, {"*": "-0.1"}, "5"),
        "surveillance": review_paper_journal,
        "attribution": lambda: paper_book_attribution(NOW),
        "strategy": paper_strategy_pnl,
    }


def test_clean_book_still_ready(book):
    for name, fn in _reports().items():
        report = fn()
        assert report["state"] in ("ready", "reviewed"), (name, report)
        assert report["live_execution"] is False
    assert reconcile()["passed"] is True
    assert reconciliation_report()["passed"] is True


@pytest.mark.parametrize("statements", [
    ["UPDATE paper_exec_meta SET cash='abc'"],
    ["UPDATE paper_exec_meta SET cash='NaN'"],
    ["UPDATE paper_exec_marks SET price='NaN'",
     "UPDATE paper_exec_meta SET unrealized_pnl='NaN'"],
    ["UPDATE paper_exec_marks SET price='Infinity'",
     "UPDATE paper_exec_meta SET unrealized_pnl='Infinity'"],
    ["UPDATE paper_exec_positions SET quantity='abc'"],
    ["UPDATE paper_exec_meta SET realized_pnl='abc'"],
])
def test_corrupt_stored_values_fail_closed_everywhere(book, statements):
    with sqlite3.connect(book) as conn:
        for statement in statements:
            conn.execute(statement)
    for name, fn in _reports().items():
        report = fn()  # must not raise
        assert report["state"] == "unavailable", (name, report)
        assert report["reason"] == "reconciliation_break", (name, report)
        assert report["live_execution"] is False
    state = reconcile()
    assert state["passed"] is False
    assert state["breaks"]
    report = reconciliation_report()
    assert report["passed"] is False
    assert report["breaks"]
    assert report["live_execution"] is False
    # The submit path rejects with the established reconciliation_break
    # ValueError instead of leaking InvalidOperation/OverflowError.
    with pytest.raises(ValueError, match="reconciliation_break"):
        submit_paper_order(
            client_order_id="buy2", symbol="BTC", side="BUY", quantity="1",
            price="100", fee="0", observed_at=FRESH, now=NOW,
            risk_service_available=True, kill_switch_active=False,
        )
