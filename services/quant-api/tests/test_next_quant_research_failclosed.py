"""Next-gaps quant core: research diagnostics must fail closed.

Bool/string coercion, case-variant identity splitting, missing-field
defaults, unbounded inputs and non-finite outputs previously passed
through backtesting / phase5 / phase6 / walk-forward / allocation /
stress previews. Paper-only throughout.
"""
from datetime import datetime, timedelta, timezone

import pytest

from osiris_api.authorized_feeds import FEED_TICK_SCHEMA
from osiris_api.backtesting import simulate_signals
from osiris_api.phase5_backtesting import run_portfolio_backtest
from osiris_api.phase6_intelligence import (
    execution_intelligence,
    macro_intelligence,
    model_validation,
    portfolio_risk_diagnostics,
    rank_strategies,
    walk_forward_validation,
)
from osiris_api.portfolio_construction import allocation_preview
from osiris_api.stress_testing import stress_portfolio
from osiris_api.walk_forward import (
    MomentumReferenceModel,
    WalkForwardRejection,
    governance_record,
    run_walk_forward,
)


# --- backtesting.simulate_signals ---

@pytest.mark.parametrize("signals,returns", [
    ([True, 0.5], [0.0, 0.1]),
    (["0.5", 0.5], [0.0, 0.1]),
    ([0.5, 0.5], [0.0, "0.1"]),
    ([0.5, 0.5], [0.0, True]),
])
def test_simulate_rejects_bool_and_string_coercion(signals, returns):
    with pytest.raises(ValueError):
        simulate_signals(signals, returns)


@pytest.mark.parametrize("cost", [True, "5", 10_001.0, 1e308])
def test_simulate_rejects_unbounded_or_coerced_cost(cost):
    with pytest.raises(ValueError):
        simulate_signals([1.0, 1.0], [0.0, 0.0],
                         cost_bps_per_unit_turnover=cost)


def test_simulate_rejects_net_return_at_or_below_minus_100pct():
    # Short exposure into a huge up move: equity would go hugely
    # negative and max_drawdown >> 1, which is not a drawdown.
    with pytest.raises(ValueError):
        simulate_signals([-1.0, -1.0], [0.0, 1e308])


def test_simulate_rejects_nonfinite_equity():
    with pytest.raises(ValueError):
        simulate_signals([1.0, 1.0, 1.0], [0.0, 1e308, 1e308])


def test_simulate_rejects_unbounded_series():
    with pytest.raises(ValueError):
        simulate_signals([0.0] * 100_001, [0.0] * 100_001)


def test_simulate_happy_path_unchanged():
    out = simulate_signals([0.5, 0.5], [0.0, 0.1])
    assert out["total_return"] == pytest.approx(0.05)
    assert out["execution"] == "not_simulated"


# --- phase5 portfolio backtest ---

def _p5(returns, weights, **kw):
    return run_portfolio_backtest(returns, weights, **kw)


def test_phase5_rejects_case_variant_asset_identity():
    with pytest.raises(ValueError):
        _p5([{"A": 0.0, "a": 0.0}] * 3, [{"A": 0.5, "a": 0.5}] * 3)


@pytest.mark.parametrize("returns,weights", [
    ([{"A": True}] * 3, [{"A": 0.5}] * 3),
    ([{"A": 0.0}] * 3, [{"A": "0.5"}] * 3),
    ([{"A": 0.0}] * 3, [{"A": True}] * 3),
])
def test_phase5_rejects_bool_string_coercion(returns, weights):
    with pytest.raises(ValueError):
        _p5(returns, weights)


@pytest.mark.parametrize("kw", [
    {"commission_bps": True},
    {"commission_bps": "5"},
    {"commission_bps": 10_001.0},
    {"periods_per_year": True},
    {"periods_per_year": 252.0},
    {"max_gross_leverage": "1"},
    {"initial_capital": "1000"},
])
def test_phase5_rejects_coerced_scalars(kw):
    with pytest.raises(ValueError):
        _p5([{"A": 0.0}] * 3, [{"A": 0.5}] * 3, **kw)


def test_phase5_rejects_nonfinite_equity_outputs():
    with pytest.raises(ValueError):
        _p5([{"A": 0.0}, {"A": 1e308}, {"A": 1e308}],
            [{"A": 1.0}] * 3, initial_capital=1e308)


def test_phase5_rejects_unbounded_rows_and_assets():
    with pytest.raises(ValueError):
        _p5([{"A": 0.0}] * 100_001, [{"A": 0.5}] * 100_001)
    many = {f"A{i}": 0.0 for i in range(1001)}
    with pytest.raises(ValueError):
        _p5([many] * 3, [{k: 0.0 for k in many}] * 3)


def test_phase5_rejects_non_dict_rows():
    with pytest.raises(ValueError):
        _p5([[0.0]] * 3, [{"A": 0.5}] * 3)


# --- phase6 diagnostics ---

@pytest.mark.parametrize("train,test,step", [
    (2.5, 1, None), (2, 1.5, None), (2, 1, 0.5),
    (True, 1, None), (2, True, None), ("2", 1, None),
])
def test_phase6_walk_forward_rejects_non_integer_sizes(train, test, step):
    with pytest.raises(ValueError):
        walk_forward_validation([0.01] * 10, train, test, step)


def test_phase6_walk_forward_rejects_coerced_returns_and_unbounded():
    with pytest.raises(ValueError):
        walk_forward_validation([True, "0.01", 0.01], 2, 1)
    with pytest.raises(ValueError):
        walk_forward_validation([0.01] * 100_001, 2, 1)


def test_phase6_risk_rejects_case_variant_and_coercion():
    with pytest.raises(ValueError):
        portfolio_risk_diagnostics(
            {"A": [0.1, 0.1], "a": [0.1, 0.1]}, {"A": 0.5, "a": 0.5})
    with pytest.raises(ValueError):
        portfolio_risk_diagnostics({"A": [0.1, 0.2]}, {"A": "1"})
    with pytest.raises(ValueError):
        portfolio_risk_diagnostics({"A": [0.1, 0.2]}, {"A": 1},
                                   periods_per_year=True)


def test_phase6_risk_rejects_overflow_instead_of_crashing():
    with pytest.raises(ValueError):
        portfolio_risk_diagnostics({"A": [1e308, 1e308]}, {"A": 1e308})


@pytest.mark.parametrize("args", [
    ("10", 1000, 1, 0.02), (True, 1000, 1, 0.02),
    (1e308, 1e-308, 1, 1),  # participation/impact overflow to inf
])
def test_phase6_execution_rejects_coercion_and_overflow(args):
    with pytest.raises(ValueError):
        execution_intelligence(*args)


def test_phase6_model_validation_rejects_bool_accuracy():
    with pytest.raises(ValueError):
        model_validation([0, 1], [0, 1], True, True)
    with pytest.raises(ValueError):
        model_validation([0, 1], [0, 1], "0.9", 0.8)


def test_phase6_macro_rejects_coercion():
    with pytest.raises(ValueError):
        macro_intelligence("0.1", 0.2, -0.1, 0.3)
    with pytest.raises(ValueError):
        macro_intelligence(True, 0.2, -0.1, 0.3)


def test_phase6_rank_rejects_missing_fields_not_zero_defaults():
    # Missing drawdown/turnover used to default to 0 (the best value).
    with pytest.raises(ValueError):
        rank_strategies([{"name": "x"}])
    with pytest.raises(ValueError):
        rank_strategies([{"name": "x", "oos_sharpe": 1.0}])


def test_phase6_rank_rejects_case_variant_duplicates_and_coercion():
    base = {"oos_sharpe": 1.0, "max_drawdown": -0.1, "turnover": 1.0}
    with pytest.raises(ValueError):
        rank_strategies([{"name": "A", **base}, {"name": "a", **base}])
    with pytest.raises(ValueError):
        rank_strategies([{"name": "A", **base, "trials_tested": 1.9}])
    with pytest.raises(ValueError):
        rank_strategies([{"name": "A", **base, "trials_tested": True}])
    with pytest.raises(ValueError):
        rank_strategies([{"name": 123, **base}])
    with pytest.raises(ValueError):
        rank_strategies([{"name": "A", **base}], multiple_testing_penalty=True)


# --- walk_forward harness ---

NOW = datetime(2026, 11, 8, 12, 0, 0, tzinfo=timezone.utc)
START = NOW - timedelta(hours=3)


def _ticks(prices):
    out = []
    for i, price in enumerate(prices):
        event = START + timedelta(seconds=60 * i)
        out.append({
            "schema": FEED_TICK_SCHEMA, "symbol": "BTC-USD",
            "source": "unit-test", "event_time": event.isoformat(),
            "available_time": (event + timedelta(seconds=1)).isoformat(),
            "received_time": (event + timedelta(seconds=2)).isoformat(),
            "price": str(price),
        })
    return out


def _run(ticks, **kw):
    cfg = {"symbol": "BTC-USD", "model_factory": MomentumReferenceModel,
           "now": NOW, "train_min": 8, "test_size": 4, "step": 4}
    cfg.update(kw)
    return run_walk_forward(ticks, **cfg)


def test_walk_forward_rejects_bool_step_and_cost():
    ticks = _ticks([100 + i for i in range(24)])
    with pytest.raises(WalkForwardRejection):
        _run(ticks, step=True)
    with pytest.raises(WalkForwardRejection):
        _run(ticks, cost_bps_per_unit_turnover=True)
    with pytest.raises(WalkForwardRejection):
        _run(ticks, cost_bps_per_unit_turnover="5")


def test_walk_forward_rejects_price_ratio_overflow():
    prices = ["1e-308"] + ["1e308"] * 23
    with pytest.raises(WalkForwardRejection):
        _run(_ticks(prices))


def test_walk_forward_rejects_coerced_model_exposure():
    class StringModel:
        def fit(self, visible): pass
        def exposure(self, visible): return "0.5"
    with pytest.raises(WalkForwardRejection):
        _run(_ticks([100 + i for i in range(24)]),
             model_factory=StringModel)


def test_momentum_model_rejects_bool_config():
    with pytest.raises(WalkForwardRejection):
        MomentumReferenceModel(window=True)
    with pytest.raises(WalkForwardRejection):
        MomentumReferenceModel(scale=True)


def test_governance_rejects_nonfinite_params_and_bad_report():
    report = _run(_ticks([100 + i for i in range(24)]))
    with pytest.raises(WalkForwardRejection):
        governance_record(model_id="m", model_version="1",
                          params={"x": float("nan")}, report=report)
    bad = dict(report, report_sha256="not-a-digest")
    with pytest.raises(WalkForwardRejection):
        governance_record(model_id="m", model_version="1",
                          params={}, report=bad)
    missing = {k: v for k, v in report.items() if k != "data_sha256"}
    with pytest.raises(WalkForwardRejection):
        governance_record(model_id="m", model_version="1",
                          params={}, report=missing)


# --- allocation / stress identity splitting ---

def test_allocation_rejects_case_variant_symbols():
    with pytest.raises(ValueError):
        allocation_preview([{"symbol": "AAPL", "volatility": 0.2},
                            {"symbol": "aapl", "volatility": 0.2}])


def test_allocation_rejects_case_variant_scenario_ids():
    with pytest.raises(ValueError):
        allocation_preview(
            [{"symbol": "A", "volatility": 0.2}],
            scenarios=[{"id": "Crash", "shocks": {"A": -0.1}},
                       {"id": "crash", "shocks": {"A": -0.2}}])


def test_stress_rejects_case_variant_scenario_names():
    with pytest.raises(ValueError):
        stress_portfolio({
            "positions": {"A": 100.0},
            "scenarios": [{"name": "Crash", "shocks": {"A": -0.1}},
                          {"name": "crash", "shocks": {"A": -0.2}}]})
