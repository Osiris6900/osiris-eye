"""#395: unified strategy/symbol/fees/slippage/price-movement attribution.

Tags and arrival references come only from order decisions journaled in
the canonical paper ledger. Missing tags/references are counted as
uncovered, never zero-filled into a complete-looking total.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app

# Paper execution GETs require research-read RBAC; viewer is denied.
ANALYST = {"Authorization": "Bearer " + "fixture-analyst-token-rbac41"}
from osiris_api.paper_attribution import paper_book_attribution
from osiris_api.paper_execution import (
    initialize_paper_account,
    mark_to_market,
    snapshot,
    submit_paper_order,
)
from osiris_api.research_lab import attribution as brinson_module
from osiris_api.risk import RiskLimits

NOW = "2026-11-23T15:00:00+00:00"
FRESH = "2026-11-23T14:59:30+00:00"
LIMITS = RiskLimits(
    max_order_notional=100_000, max_position_notional=100_000,
    max_daily_loss=100_000, max_gross_exposure=100_000,
)


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control-rbac.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(
        {"analyst": "fixture-analyst-token-rbac41"}))
    # The configured control store must exist before paper risk is
    # admitted (broker-reservation inventory gate fails closed on a
    # missing file); creating it seeds the empty inventory.
    from osiris_api.control_plane.database import Database
    Database(str(tmp_path / "control-rbac.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    initialize_paper_account("100000", LIMITS)


def _order(key, symbol, side, price, quantity="1", fee="0", strategy=None, reference=None):
    result = submit_paper_order(
        client_order_id=key, symbol=symbol, side=side, quantity=quantity, price=price,
        fee=fee, observed_at=FRESH, now=NOW, risk_service_available=True,
        kill_switch_active=False, strategy_id=strategy, reference_price=reference,
    )
    assert result["status"] == "filled", result


def test_strategy_symbol_fees_slippage_price_movement_cross_foot(book):
    # alpha: buy 2 @100 (arrival 99 -> adverse slippage 2), sell 1 @110 fee 1
    # (arrival 112 -> slippage 2). beta: buy 2 ETH @50 (arrival 51 -> -2).
    _order("a-buy", "BTC", "BUY", "100", quantity="2", strategy="alpha", reference="99")
    mark_to_market({"BTC": "110"}, observed_at=FRESH, now=NOW)
    _order("a-sell", "BTC", "SELL", "110", fee="1", strategy="alpha", reference="112")
    _order("b-buy", "ETH", "BUY", "50", quantity="2", strategy="beta", reference="51")
    mark_to_market({"BTC": "110", "ETH": "40"}, observed_at=FRESH, now=NOW)
    before = snapshot()
    report = paper_book_attribution(NOW)
    assert report["state"] == "ready" and report["reconciled_to_account"] is True
    assert report["strategy_attributed"] is True
    assert report["slippage_attributed"] is True
    assert report["fill_count"] == 3
    assert report["strategy_tagged_fill_count"] == 3
    assert report["slippage_fill_count"] == 3
    assert report["slippage"] == "2"  # 2 + 2 - 2, diagnostic only
    assert report["slippage_is_diagnostic_not_additional_pnl"] is True
    assert report["unrealized_pnl_attributed_by_strategy"] is False
    assert report["live_trading_authorized"] is False
    assert report["strategies"] == [
        {"strategy_id": "alpha", "realized_pnl": "9", "fees": "1",
         "realized_price_movement": "10", "slippage": "4", "fills": 2,
         "slippage_fill_count": 2},
        {"strategy_id": "beta", "realized_pnl": "0", "fees": "0",
         "realized_price_movement": "0", "slippage": "-2", "fills": 1,
         "slippage_fill_count": 1},
    ]
    symbols = {row["symbol"]: row for row in report["symbols"]}
    assert symbols["BTC"]["slippage"] == "4"
    assert symbols["ETH"]["slippage"] == "-2"
    # Identity still holds and slippage is not double-counted into P&L.
    assert report["price_movement"] == "0"
    assert report["realized_pnl"] == before["realized_pnl"] == "9"
    assert snapshot() == before and report["book_mutated"] is False


def test_partial_coverage_is_counted_never_zero_filled(book):
    _order("tagged", "BTC", "BUY", "100", strategy="alpha", reference="99")
    _order("bare", "BTC", "SELL", "110")  # no tag, no arrival reference
    report = paper_book_attribution(NOW)
    assert report["state"] == "ready"
    assert report["strategy_attributed"] is False
    assert report["slippage_attributed"] is False
    assert report["strategy_tagged_fill_count"] == 1
    assert report["slippage_fill_count"] == 1
    assert report["slippage"] == "1"  # covered fills only
    untagged = [r for r in report["strategies"] if r["strategy_id"] is None]
    assert untagged == [{"strategy_id": None, "realized_pnl": "10", "fees": "0",
                         "realized_price_movement": "10", "slippage": None,
                         "fills": 1, "slippage_fill_count": 0}]
    assert report["symbols"][0]["slippage_fill_count"] == 1


def test_no_reference_anywhere_reports_slippage_unavailable(book):
    _order("buy", "BTC", "BUY", "100", strategy="alpha")
    _order("sell", "BTC", "SELL", "110", strategy="alpha")
    report = paper_book_attribution(NOW)
    assert report["strategy_attributed"] is True
    assert report["slippage_attributed"] is False
    assert report["slippage"] is None
    assert report["strategies"][0]["slippage"] is None


def test_http_caller_cannot_inject_strategy_or_slippage(book):
    _order("buy", "BTC", "BUY", "100", strategy="alpha", reference="99")
    _order("sell", "BTC", "SELL", "110", strategy="alpha", reference="111")
    body = TestClient(app).get("/paper/execution/attribution", headers=ANALYST, params={
        "as_of": NOW, "strategy": "forged", "slippage": "0", "pnl": "999999",
    }).json()
    assert body["strategy_attributed"] is True
    assert body["slippage"] == "2"
    assert [r["strategy_id"] for r in body["strategies"]] == ["alpha"]


def test_brinson_rejects_string_and_bool_weights():
    for bad in ({"A": "1.0"}, {"A": True}):
        with pytest.raises(ValueError):
            brinson_module.brinson(bad, {"A": 1.0}, {"A": 0.1}, {"A": 0.1})
