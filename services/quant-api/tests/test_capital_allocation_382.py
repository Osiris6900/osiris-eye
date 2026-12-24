"""#382 capital allocation: budgets/limits are ceilings, fail-closed.

Paper-only. Nothing here authorizes live trading or signs off limits;
operator paper-limit sign-off remains external.
"""
from __future__ import annotations

import math
import sqlite3

import pytest

from osiris_api.paper_capital import paper_capital_usage
from osiris_api.paper_execution import (
    initialize_paper_account,
    mark_to_market,
    submit_paper_order,
)
from osiris_api.phase8_systems import portfolio_risk_governor
from osiris_api.phase10_systems import allocate_risk_budget, monitor_portfolio_risk
from osiris_api.research_lab import capital
from osiris_api.risk import RiskLimits

NOW = "2026-11-23T15:00:00+00:00"
FRESH = "2026-11-23T14:59:30+00:00"


# --- research-lab budget primitive -------------------------------------

def test_cent_rounding_never_allocates_more_than_the_budget():
    # 200 x 0.5% of 1.00: round-half-up gave each 0.01 (2.00 total).
    out = capital.risk_budget(
        [{"id": str(i), "risk_share": 0.005} for i in range(200)], 1.0, 0.4)
    assert out["allocated"] <= 1.0
    assert sum(out["allocations"].values()) <= 1.0
    assert out["unallocated"] >= 0
    assert out["live_trading_authorized"] is False


def test_allocation_never_exceeds_capped_weight():
    out = capital.risk_budget(
        [{"id": "a", "risk_share": 0.4}, {"id": "b", "risk_share": 0.6}],
        0.03, 0.4)
    assert all(v <= 0.4 * 0.03 for v in out["allocations"].values())
    assert out["allocated"] + out["unallocated"] <= 0.03 + 1e-9


def test_missing_risk_share_is_not_a_silent_zero_budget():
    with pytest.raises(ValueError):
        capital.risk_budget([{"id": "a"}], 100.0)


def test_aggregate_exposure_empty_or_overflowing_fails_closed():
    empty = capital.aggregate_exposure({}, 100)
    assert empty["within_limit"] is False and empty["fail_closed"] is True
    over = capital.aggregate_exposure({"a": 1e308, "b": 1e308}, 1e308)
    assert over["within_limit"] is False and over["fail_closed"] is True
    assert over["gross_exposure"] is None  # no inf total is published
    assert capital.aggregate_exposure({" ": 1}, 100)["fail_closed"] is True


def test_drawdown_stop_is_deterministic_at_the_boundary():
    assert capital.drawdown_guard(80, 100, 0.2)["halt"] is True
    assert capital.drawdown_guard(80.01, 100, 0.2)["halt"] is False
    assert capital.drawdown_guard(120, 100, 0.2)["drawdown_fraction"] == 0.0


# --- phase-10 allocator / monitor (caller-supplied, paper-only) ---------

def test_phase10_whitespace_duplicate_cannot_double_the_cap():
    with pytest.raises(ValueError):
        allocate_risk_budget(
            [{"strategy": "s1", "risk_adjusted_score": 1},
             {"strategy": " s1", "risk_adjusted_score": 1}], 100, 0.4)
    with pytest.raises(ValueError):
        allocate_risk_budget(
            [{"strategy": "s1", "risk_adjusted_score": 1},
             {"strategy": "s1", "risk_adjusted_score": 2}], 100, 0.4)
    with pytest.raises(ValueError):
        allocate_risk_budget(
            [{"strategy": "  ", "risk_adjusted_score": 1}], 100, 0.4)
    with pytest.raises(ValueError):
        allocate_risk_budget(
            [{"strategy": "a", "risk_adjusted_score": 1e308},
             {"strategy": "b", "risk_adjusted_score": 1e308}], 100, 0.4)
    out = allocate_risk_budget(
        [{"strategy": " a ", "risk_adjusted_score": 3},
         {"strategy": "b", "risk_adjusted_score": 1}], 100, 0.4)
    assert [a["strategy"] for a in out["allocations"]] == ["a", "b"]
    assert all(a["weight"] <= 0.4 for a in out["allocations"])
    assert out["paper_only"] is True
    assert out["live_trading_authorized"] is False


def test_phase10_monitor_merges_whitespace_names_before_the_limit():
    out = monitor_portfolio_risk(
        [{"asset": "A", "market_value": 40},
         {"asset": " A", "market_value": 40}], 100, max_name_weight=0.5)
    assert out["status"] == "breach"
    assert out["asset_weights"] == {"A": 0.8}
    assert out["new_risk_allowed"] is False
    assert out["live_trading_authorized"] is False
    with pytest.raises(ValueError):
        monitor_portfolio_risk([], 100, confidence="high")
    with pytest.raises(ValueError):
        monitor_portfolio_risk(
            [{"asset": "A", "market_value": 1e308},
             {"asset": "B", "market_value": 1e308}], 100)


def test_phase8_governor_merges_whitespace_names_before_the_limit():
    out = portfolio_risk_governor(
        [{"asset": "A", "nav": 100, "market_value": 40},
         {"asset": " A", "nav": 100, "market_value": 40}],
        2.0, 0.5, 0.0, 0.2)
    assert out["status"] == "blocked"
    assert "single_name_concentration_limit" in out["breaches"]
    assert out["live_trading_authorized"] is False
    with pytest.raises(ValueError):
        portfolio_risk_governor(
            [{"asset": 7, "nav": 100, "market_value": 1}], 2.0, 0.5, 0.0, 0.2)


# --- canonical paper book report ----------------------------------------

@pytest.fixture
def book(tmp_path, monkeypatch):
    path = tmp_path / "paper.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH",
                       str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    initialize_paper_account("100000", RiskLimits(
        max_order_notional=100_000, max_position_notional=100_000,
        max_daily_loss=100_000, max_gross_exposure=100_000))
    return path


def _order(key, side, price, quantity="1", working=False):
    result = submit_paper_order(
        client_order_id=key, symbol="BTC", side=side, quantity=quantity,
        price=price, fee="0", observed_at=FRESH, now=NOW,
        risk_service_available=True, kill_switch_active=False,
        working=working)
    assert result["status"] in {"filled", "accepted"}, result


def test_resting_sells_beyond_holdings_publish_no_totals(book):
    _order("buy", "BUY", "100")
    mark_to_market({"BTC": "100"}, observed_at=FRESH, now=NOW)
    _order("sell-1", "SELL", "100", working=True)
    # The order gate already rejects a second full-holding resting sell;
    # this guards a legacy/corrupt book where committed sells exceed the
    # holding anyway. Whichever layer catches it, no totals may publish.
    with sqlite3.connect(book) as conn:
        conn.execute("UPDATE paper_exec_orders SET leaves_quantity='2' "
                     "WHERE client_order_id='sell-1'")
    report = paper_capital_usage(NOW)
    assert report["state"] in {"incomplete", "unavailable"}
    assert report["gross_exposure"] is None
    assert report["stop_breached"] is None
    assert report["live_execution"] is False


def test_non_positive_mark_publishes_no_totals(book):
    _order("buy", "BUY", "100")
    mark_to_market({"BTC": "100"}, observed_at=FRESH, now=NOW)
    with sqlite3.connect(book) as conn:
        conn.execute("UPDATE paper_exec_marks SET price='-5' WHERE symbol='BTC'")
    report = paper_capital_usage(NOW)
    assert report["state"] in {"incomplete", "unavailable"}
    assert report["gross_exposure"] is None
    assert report["equity"] is None


def test_non_finite_stored_limit_fails_closed_not_500(book):
    with sqlite3.connect(book) as conn:
        conn.execute(
            "UPDATE paper_exec_meta SET max_gross_exposure='NaN' WHERE id=1")
    report = paper_capital_usage(NOW)
    assert report["state"] == "unavailable"
    assert report["gross_exposure"] is None
    assert report["stop_breached"] is None


def test_non_numeric_stored_cash_fails_closed_not_500(book):
    with sqlite3.connect(book) as conn:
        conn.execute("UPDATE paper_exec_meta SET cash='garbage' WHERE id=1")
    report = paper_capital_usage(NOW)
    assert report["state"] == "unavailable"
    assert report["equity"] is None


def test_negative_resting_buy_cannot_hide_exposure(book):
    _order("bid", "BUY", "30", working=True)
    with sqlite3.connect(book) as conn:
        conn.execute("UPDATE paper_exec_orders SET price='-30'")
    report = paper_capital_usage(NOW)
    assert report["state"] == "unavailable"
    assert report["gross_exposure"] is None


def test_drawdown_and_headroom_are_exact(book):
    _order("buy", "BUY", "100", quantity="10")
    mark_to_market({"BTC": "90"}, observed_at=FRESH, now=NOW)
    report = paper_capital_usage(NOW)
    assert report["state"] == "ready"
    assert report["equity"] == "99900"
    assert report["drawdown_from_inception"] == "0.001"
    assert report["gross_exposure"] == "900"
    assert math.isfinite(float(report["exposure_headroom"]))


def test_case_variant_strategy_cannot_double_the_cap():
    with pytest.raises(ValueError, match="duplicate strategy"):
        allocate_risk_budget(
            [{"strategy": "S1", "risk_adjusted_score": 1},
             {"strategy": "s1", "risk_adjusted_score": 1}], 100, 0.4)


def test_case_variant_name_merges_before_single_name_limit():
    out = monitor_portfolio_risk(
        [{"asset": "AAPL", "market_value": 20},
         {"asset": "aapl", "market_value": 20}], 100)
    assert out["status"] == "breach"
    assert out["asset_weights"] == {"AAPL": 0.4}
    assert out["new_risk_allowed"] is False
    governed = portfolio_risk_governor(
        [{"asset": "AAPL", "nav": 100, "market_value": 20},
         {"asset": "aapl", "nav": 100, "market_value": 20}],
        2.0, 0.25, 0.0, 0.1)
    assert governed["status"] == "blocked"
    assert governed["largest_name_weight"] == 0.4


def test_huge_int_governor_input_fails_closed_not_crash():
    with pytest.raises(ValueError, match="finite"):
        portfolio_risk_governor(
            [{"asset": "A", "nav": 10 ** 400, "market_value": 1}],
            2.0, 0.25, 0.0, 0.1)
