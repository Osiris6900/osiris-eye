"""Sys70 Team B deepening: systems 9 / 10 / 16 / 17 (paper-only).

Regression tests for real gaps found by audit: far-away depth gaming
book imbalance, float allocation/POV rounding, median liquidity
hiding stressed days, Amihud mean overflow, backtest drift-turnover
and final-liquidation cost omission, integrity-audit symbol/cost/
bound gaps, and walk-forward label-horizon purge. No system is
promoted; all remain partial, paper-only.
"""
from fractions import Fraction

import pytest

from osiris_api import backtesting, paper_execution_realism, phase5_backtesting
from osiris_api.prod_services import liquidity_service
from osiris_api.research_lab import (
    backtest_integrity,
    execution_schedule,
    liquidity,
    liquidity_score,
    order_book_analytics,
    walk_forward,
)

# --- System 9: order book & microstructure ---------------------------

BIDS = [{"price": 99.0, "quantity": 10.0},
        {"price": 98.0, "quantity": 20.0}]
ASKS = [{"price": 101.0, "quantity": 30.0},
        {"price": 102.0, "quantity": 10.0}]


def test_order_book_concentration_and_near_touch():
    out = order_book_analytics.evaluate_order_book(BIDS, ASKS)
    assert out["bid_depth_concentration"]["top_level_share"] == \
        pytest.approx(1 / 3)
    assert out["ask_depth_concentration"]["top_level_share"] == \
        pytest.approx(0.75)
    assert out["bid_depth_concentration"]["depth_hhi"] == \
        pytest.approx((1 / 3) ** 2 + (2 / 3) ** 2)
    # Inside 100 bps of mid 100: bid 10 vs ask 30.
    assert out["near_touch_depth_imbalance"] == pytest.approx(-0.5)
    assert out["live_trading_authorized"] is False


def test_order_book_far_away_depth_does_not_mask_thin_touch():
    bids = [{"price": 99.0, "quantity": 1.0},
            {"price": 50.0, "quantity": 100_000.0}]
    asks = [{"price": 101.0, "quantity": 100.0}]
    out = order_book_analytics.evaluate_order_book(bids, asks)
    assert out["depth_imbalance"] > 0.99  # whole book looks bid-heavy
    assert out["near_touch_depth_imbalance"] < -0.9  # touch is not
    assert out["bid_depth_concentration"]["top_level_share"] < 0.001


def test_order_book_walk_vwap_exact_and_inside_price_range():
    out = order_book_analytics.evaluate_order_book(
        BIDS, ASKS, trade_quantity=35.0)
    buy = out["walk_the_book"]["buy"]
    exact = float((Fraction(30) * 101 + Fraction(5) * 102) / 35)
    assert buy["vwap"] == exact
    assert 101.0 <= buy["vwap"] <= buy["worst_price"]
    assert buy["filled_quantity"] + buy["unfilled_quantity"] == 35.0


# --- System 10: smart execution simulator ----------------------------

def test_schedule_exact_allocation_at_large_scale():
    volumes = [10 ** 15, 10 ** 15 - 1, 7]
    total = 10 ** 15
    out = execution_schedule.plan_execution_schedule(
        total, volumes, strategy="vwap")
    quantities = [s["quantity"] for s in out["slices"]]
    assert sum(quantities) == total
    weight_sum = sum(volumes)
    for quantity, volume in zip(quantities, volumes):
        exact_share = Fraction(total * volume, weight_sum)
        assert abs(Fraction(quantity) - exact_share) < 1


def test_schedule_pov_decimal_rate_not_binary_float():
    # 0.29 * 100 == 28.999... in float; the caller's 29% cap is 29.
    out = execution_schedule.plan_execution_schedule(
        1000, [100], strategy="pov", max_participation_rate=0.29)
    assert out["slices"][0]["quantity"] == 29
    assert out["slices"][0]["participation_cap_breach"] is False


def test_schedule_shape_diagnostics():
    out = execution_schedule.plan_execution_schedule(
        90, [0, 100, 100], strategy="twap")
    assert out["slices_in_zero_volume_intervals"] == 1
    assert out["max_observed_participation_rate"] == pytest.approx(0.3)
    assert out["completion_interval"] == 2
    assert out["schedule_concentration_hhi"] == pytest.approx(1 / 3)
    assert out["live_trading_authorized"] is False


def _scenario():
    return paper_execution_realism.evaluate_scenario(
        asset_class="crypto", side="BUY", quantity="10",
        reference_price="100", displayed_depth_quantity="1000",
        available_cash="100000", held_quantity="5")


def test_scenario_cash_position_binding_rejects_tamper():
    scenario = _scenario()
    terms = paper_execution_realism.scenario_order_terms(scenario)
    assert terms["freshness_evaluated"] is False
    for field in ("cash_after", "position_after",
                  "available_cash_before", "held_quantity_before"):
        tampered = {**scenario, field: "999999999"}
        with pytest.raises(ValueError):
            paper_execution_realism.scenario_order_terms(tampered)
    missing = {k: v for k, v in scenario.items()
               if k != "available_cash_before"}
    with pytest.raises(ValueError):
        paper_execution_realism.scenario_order_terms(missing)


# --- System 16: liquidity intelligence -------------------------------

def _good(n=3):
    return [{"traded_value": 1e7, "absolute_return": 0.001,
             "spread_bps": 2.0, "displayed_depth_value": 5e6,
             "observed_at_ms": 1000} for _ in range(n)]


def test_liquidity_tail_guard_downgrades_gamed_median():
    bad = [{"traded_value": 10.0, "absolute_return": 0.5,
            "spread_bps": 5000.0, "displayed_depth_value": 0.0,
            "observed_at_ms": 1000} for _ in range(2)]
    out = liquidity_score.evaluate_liquidity(
        _good() + bad, order_value=1e6, as_of_ms=1000, max_age_ms=1000)
    assert out["composite_score"] > 70.0  # median still looks liquid
    assert out["stressed_observations"] == 2
    assert out["stressed_observation_fraction"] == pytest.approx(0.4)
    assert out["tail_guard_applied"] is True
    assert out["verdict"] == "marginal_for_order_size"
    assert out["distinct_observation_timestamps"] == 1
    assert out["live_trading_authorized"] is False


def test_liquidity_clean_sample_not_downgraded():
    out = liquidity_score.evaluate_liquidity(
        _good(5), order_value=1e6, as_of_ms=1000, max_age_ms=1000)
    assert out["stressed_observations"] == 0
    assert out["tail_guard_applied"] is False
    assert out["verdict"] == "liquid_for_order_size"
    assert out["amihud_implied_move_bps_for_order"] == \
        pytest.approx(0.001 / 1e7 * 1e6 * 10_000.0)


def test_amihud_mean_of_huge_finite_ratios():
    assert liquidity.amihud([1e308, 1e308], [1.0, 1.0]) == \
        pytest.approx(1e308)
    out = liquidity_service.amihud_with_cache(
        [1e308, 1e308], [1.0, 1.0], ttl=0)
    assert out["amihud"] == pytest.approx(1e308)
    assert out["live_trading_authorized"] is False


# --- System 17: backtesting engine -----------------------------------

def test_simulate_signals_reports_open_exposure_liquidation_cost():
    out = backtesting.simulate_signals(
        [1, 1, 1], [0, 0.1, 0.1], cost_bps_per_unit_turnover=100)
    assert out["open_exposure_at_end"] == 1.0
    assert out["final_liquidation_cost_fraction"] == pytest.approx(0.01)
    assert out["final_liquidation_cost_included_in_total_return"] is False
    assert out["total_return_after_liquidation_cost"] < out["total_return"]
    assert out["total_return_after_liquidation_cost"] == pytest.approx(
        1.199 * 0.99 - 1)
    assert out["live_trading_authorized"] is False


def test_portfolio_backtest_charges_drift_rebalancing_turnover():
    # Constant 50/50 target; A doubles in period 1, so rebalancing
    # back to 50/50 trades ~1/3 of the book in period 2.
    out = phase5_backtesting.run_portfolio_backtest(
        [{"A": 0, "B": 0}, {"A": 1.0, "B": 0}, {"A": 0, "B": 0}],
        [{"A": 0.5, "B": 0.5}] * 3,
        commission_bps=100)
    assert out["turnover_basis"] == "target_vs_drifted_holdings"
    assert out["total_turnover"] > 1.3
    assert out["portfolio_returns"][1] < 0  # drift rebalance cost
    assert out["open_gross_exposure_at_end"] == pytest.approx(1.0, abs=0.01)
    assert out["final_liquidation_cost_fraction"] > 0
    assert out["ending_equity_after_liquidation_cost"] < \
        out["ending_equity"]
    assert out["live_trading_authorized"] is False


UNIVERSE = [{"symbol": "AAPL",
             "member_from": "2020-01-01T00:00:00Z", "member_to": None}]


def test_integrity_symbol_case_and_padding_are_one_asset():
    trade = {"symbol": " aapl ", "time": "2021-01-01T00:00:00Z",
             "fee": 1.0, "slippage": 0.5}
    out = backtest_integrity.audit(UNIVERSE, [trade])
    assert out["pass"] is True
    assert out["symbols_in_universe"] == 1


def test_integrity_zero_cost_trades_disclosed_not_silent():
    trade = {"symbol": "AAPL", "time": "2021-01-01T00:00:00Z",
             "fee": 0, "slippage": 0}
    out = backtest_integrity.audit(UNIVERSE, [trade])
    assert out["zero_cost_trades"] == 1
    assert out["warnings"] and "zero fee" in out["warnings"][0]


def test_integrity_blank_feature_name_rejected():
    out = backtest_integrity.audit(
        UNIVERSE, [],
        [{"name": "  ", "available_at": "2021-01-01T00:00:00Z",
          "decision_time": "2021-01-02T00:00:00Z"}])
    assert out["pass"] is False


def test_integrity_violations_bounded_with_exact_count():
    trades = [{"symbol": "ZZZZ", "time": "2021-01-01T00:00:00Z",
               "fee": 1.0, "slippage": 1.0} for _ in range(5000)]
    out = backtest_integrity.audit(UNIVERSE, trades)
    assert out["pass"] is False
    assert out["violation_count"] == 5000
    assert len(out["violations"]) == 1000
    assert out["violations_truncated"] is True


def test_walk_forward_purge_must_cover_label_horizon():
    with pytest.raises(ValueError, match="label_horizon"):
        walk_forward.plan_walk_forward(
            100, train_size=40, test_size=10, purge=2, label_horizon=5)
    out = walk_forward.plan_walk_forward(
        100, train_size=40, test_size=10, purge=5, label_horizon=5)
    assert out["label_horizon"] == 5
    assert out["label_horizon_evaluated"] is True
    assert out["leakage_free_geometry"] is True
    assert out["live_trading_authorized"] is False
