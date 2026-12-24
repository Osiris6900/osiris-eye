"""Next-gaps slice A regressions: quant-api/paper/risk fail-open gaps.

Paper-only throughout: nothing here authorizes live trading.
"""
from dataclasses import replace

import pytest

from osiris_api.paper_execution_gate import PaperOrderContext, authorize_paper_order
from osiris_api.paper_workflow import evaluate_paper_workflow
from osiris_api.portfolio_optimization import optimize_portfolio
from osiris_api.portfolio_var import evaluate_portfolio_var

_OPT_BASE = {
    "expected_returns": {"A": 0.1, "B": 0.05},
    "covariance": {"A": {"A": 0.04, "B": 0.0}, "B": {"A": 0.0, "B": 0.01}},
}


@pytest.mark.parametrize("bad", [[], 0, False, ""])
def test_falsy_non_object_bounds_not_silently_dropped(bad):
    # `payload.get("bounds") or {}` read a malformed constraint as "no
    # bounds" and published an unconstrained proposal.
    with pytest.raises(ValueError, match="bounds must be an object"):
        optimize_portfolio({**_OPT_BASE, "bounds": bad})


@pytest.mark.parametrize("bad", [[], 0, False, ""])
def test_falsy_non_object_current_weights_not_silently_dropped(bad):
    with pytest.raises(ValueError, match="current_weights must be an object"):
        optimize_portfolio({**_OPT_BASE, "current_weights": bad})


def test_absent_or_empty_bounds_and_current_weights_still_work():
    for extra in ({}, {"bounds": None}, {"bounds": {}},
                  {"current_weights": None}, {"current_weights": {}}):
        result = optimize_portfolio({**_OPT_BASE, **extra})
        assert result["live_trading_authorized"] is False
        assert result["constraints_satisfied"] is True


def _var_payload(confidences):
    return {
        "returns_history": {
            "A": [0.01, -0.02] * 15,
            "B": [0.005, -0.01] * 15,
        },
        "weights": {"A": 0.5, "B": 0.5},
        "confidences": confidences,
    }


def test_confidences_colliding_at_result_key_precision_rejected():
    # 0.95001 and 0.95004 both key as "0.9500"; one requested risk level
    # silently overwrote the other in by_confidence and the backtest.
    with pytest.raises(ValueError, match="distinct at 4 decimal places"):
        evaluate_portfolio_var(_var_payload([0.95001, 0.95004]))


def test_distinct_confidences_all_reported():
    result = evaluate_portfolio_var(_var_payload([0.95, 0.99]))
    assert sorted(result["by_confidence"]) == ["0.9500", "0.9900"]
    assert result["live_trading_authorized"] is False


def _workflow(**overrides):
    base = {
        "symbol": "BTC",
        "signals": [1.0, 1.0],
        "asset_returns": [0.01, 0.01],
        "quantity": 1.0,
        "price": 100.0,
    }
    base.update(overrides)
    return evaluate_paper_workflow(**base)


def test_workflow_overflowing_notional_never_published():
    # Finite quantity/price whose product is inf used to publish
    # order_notional=inf in the (blocked) risk report.
    with pytest.raises(ValueError, match="invalid_numeric_input"):
        _workflow(quantity=1e308, price=1e308)


@pytest.mark.parametrize(
    "field", ["quantity", "price", "current_position_notional",
              "daily_pnl", "cost_bps_per_unit_turnover"])
def test_workflow_huge_int_is_invalid_input_not_overflow_crash(field):
    with pytest.raises(ValueError, match="invalid_numeric_input"):
        _workflow(**{field: 10**400})


def test_workflow_normal_notional_unchanged():
    result = _workflow()
    assert result["risk"]["order_notional"] == 100.0
    assert result["execution"]["live_execution"] is False


_GATE_BASE = PaperOrderContext(
    quantity=2,
    price=100,
    current_position_notional=0,
    daily_pnl=0,
    observation_time_ms=1000,
    decision_time_ms=1200,
    model_approved=True,
    feed_authenticated=True,
    feed_entitled=True,
    kill_switch_active=False,
    symbol="BTC",
    current_gross_exposure=0,
)


def test_gate_rejects_timestamps_beyond_nameable_instant():
    # Year-33658 feed times: _as_of() omitted the session clock and the
    # 24/7 instrument authorized anyway.
    absurd = replace(
        _GATE_BASE, observation_time_ms=10**15, decision_time_ms=10**15)
    assert authorize_paper_order(absurd) == (False, "invalid_feed_timestamp")


def test_gate_still_approves_simulation_only_at_sane_times():
    assert authorize_paper_order(_GATE_BASE) == (
        True, "approved_for_simulation_only")
