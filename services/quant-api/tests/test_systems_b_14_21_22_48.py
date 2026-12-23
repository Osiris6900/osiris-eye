"""Systems 14/21/22/48 dedicated engines: correctness + fail-closed."""
import math
import random

import pytest

from osiris_api.anomaly_detection import evaluate_anomaly
from osiris_api.monte_carlo_engine import evaluate_monte_carlo
from osiris_api.portfolio_var import evaluate_portfolio_var
from osiris_api.regime_engine import evaluate_regime


def _history(n=120, seed=3):
    rng = random.Random(seed)
    return {"A": [rng.gauss(0.001, 0.02) for _ in range(n)],
            "B": [rng.gauss(0.0005, 0.01) for _ in range(n)]}


# --- System 14: Portfolio VaR/ES -------------------------------------

def test_var_estimators_ordered_and_component_euler_sums():
    result = evaluate_portfolio_var({
        "returns_history": _history(), "weights": {"A": 0.6, "B": 0.4},
        "portfolio_value": 100_000})
    assert result["system"] == 14
    assert result["live_trading_authorized"] is False
    assert result["independent_signoff"] is False
    for entry in result["by_confidence"].values():
        for method in ("historical", "ewma_weighted", "parametric_normal"):
            assert entry[method]["expected_shortfall"] >= entry[method]["var"]
        # Euler allocation must reproduce parametric VaR exactly.
        assert entry["component_var_sum"] == pytest.approx(
            entry["parametric_normal"]["var"], abs=1e-12)
    assert (result["by_confidence"]["0.9900"]["historical"]["var"]
            > result["by_confidence"]["0.9500"]["historical"]["var"])
    assert result["by_confidence"]["0.9900"]["historical"]["var_amount"] \
        == pytest.approx(
            result["by_confidence"]["0.9900"]["historical"]["var"] * 100_000)


def test_var_known_series_historical_quantile():
    # Losses are exactly 0.00, 0.01, ..., 0.99 (returns negated).
    returns = {"A": [-i / 100 for i in range(100)]}
    result = evaluate_portfolio_var({
        "returns_history": returns, "weights": {"A": 1.0},
        "confidences": [0.95]})
    entry = result["by_confidence"]["0.9500"]
    assert entry["historical"]["var"] == pytest.approx(0.9405)
    assert entry["historical"]["expected_shortfall"] == pytest.approx(
        sum(i / 100 for i in range(95, 100)) / 5)
    assert entry["tail_reliable"] is True  # 5 effective tail obs


def test_var_split_half_backtest_and_diversification():
    result = evaluate_portfolio_var({
        "returns_history": _history(), "weights": {"A": 0.5, "B": 0.5}})
    backtest = result["split_half_backtest"]["0.9500"]
    assert backtest["observations"] == 60
    assert 0.0 <= backtest["p_value"] <= 1.0
    assert result["diversification"]["diversification_benefit"] > 0


@pytest.mark.parametrize("payload", [
    {"returns_history": _history(), "weights": {"A": 0.6, "B": 0.3}},
    {"returns_history": _history(), "weights": {"A": 1.0}},
    {"returns_history": {"A": [0.01] * 10}, "weights": {"A": 1.0}},
    {"returns_history": _history(), "weights": {"A": 0.6, "B": 0.4},
     "confidences": [1.5]},
    {"returns_history": _history(), "weights": {"A": True, "B": 0.4}},
    {"returns_history": _history(), "weights": {"A": 0.6, "B": 0.4},
     "horizon_days": 0},
    {"returns_history": _history(), "weights": {"A": 0.6, "B": 0.4},
     "surprise": 1},
])
def test_var_fails_closed(payload):
    with pytest.raises(ValueError):
        evaluate_portfolio_var(payload)


# --- System 21: Regime & change-point --------------------------------

def test_regime_detects_planted_shift():
    rng = random.Random(5)
    values = ([rng.gauss(0.002, 0.005) for _ in range(100)]
              + [rng.gauss(-0.01, 0.03) for _ in range(100)])
    result = evaluate_regime({"returns": values, "window": 20})
    assert result["system"] == 21
    assert result["calibrated_regime_model"] is False
    assert result["cusum"]["significant_at_5pct_asymptotic"] is True
    assert abs(result["cusum"]["change_point_index"] - 100) <= 10
    assert result["cusum"]["mean_before"] > result["cusum"]["mean_after"]
    assert result["block_labels"][0] in ("trending_up", "calm")
    assert result["current_regime"] in ("stress", "high_vol",
                                         "trending_down", "calm")
    for row in result["transition_matrix"].values():
        if row is not None:
            assert sum(row.values()) == pytest.approx(1.0)
    assert sum(result["regime_shares"].values()) == pytest.approx(1.0)


def test_regime_no_shift_not_significant_and_constant_series():
    rng = random.Random(9)
    result = evaluate_regime(
        {"returns": [rng.gauss(0.0, 0.01) for _ in range(200)],
         "window": 20})
    assert result["cusum"]["significant_at_5pct_asymptotic"] is False
    constant = evaluate_regime({"returns": [0.001] * 90, "window": 30})
    assert constant["cusum"]["change_point_index"] is None
    # Regression: on Python 3.11 naive sum() made this constant series
    # look volatile (sigma ~1e-18, statistic > 9, high_vol labels).
    assert constant["cusum"]["statistic"] == 0.0
    assert constant["cusum"]["significant_at_5pct_asymptotic"] is False
    assert constant["current_regime"] == "calm"


@pytest.mark.parametrize("payload", [
    {"returns": [0.01] * 30},
    {"returns": [0.01] * 90, "window": 40},
    {"returns": [0.01] * 90, "window": True},
    {"returns": [-2.0] + [0.01] * 89},
])
def test_regime_fails_closed(payload):
    with pytest.raises(ValueError):
        evaluate_regime(payload)


# --- System 22: Monte Carlo ------------------------------------------

def test_monte_carlo_bootstrap_reproducible_and_consistent():
    payload = {"mode": "block_bootstrap",
               "returns_history": _history()["A"], "paths": 2000,
               "periods": 20, "seed": 11, "block_length": 5}
    first = evaluate_monte_carlo(payload)
    second = evaluate_monte_carlo(payload)
    assert first == second  # seed-reproducible, byte for byte
    assert first["system"] == 22
    assert first["forecast_or_guarantee"] is False
    term = first["terminal_return"]
    assert term["p01"] < term["median"] < term["p99"]
    assert 0.0 <= term["probability_of_loss"] <= 1.0
    assert term["mean_standard_error"] > 0
    var95 = first["terminal_loss_var_es"]["0.9500"]
    assert var95["expected_shortfall"] >= var95["var"]
    assert var95["var"] == pytest.approx(-term["p05"])
    assert first["max_drawdown"]["p99"] >= first["max_drawdown"]["median"]


def test_monte_carlo_parametric_moments_and_antithetic():
    result = evaluate_monte_carlo({
        "mode": "gaussian", "mu": 0.0, "sigma": 0.02, "paths": 4000,
        "periods": 1, "seed": 4, "antithetic": True})
    # One period, antithetic pairs: mean is exactly mu.
    assert result["terminal_return"]["mean"] == pytest.approx(0.0, abs=1e-12)
    assert result["terminal_return"]["stdev"] == pytest.approx(0.02, rel=0.05)
    t_result = evaluate_monte_carlo({
        "mode": "student_t", "mu": 0.0, "sigma": 0.02,
        "degrees_of_freedom": 4, "paths": 4000, "periods": 1, "seed": 4})
    # Fat tails: t p01 loss exceeds gaussian p01 loss at equal variance.
    assert (t_result["terminal_loss_var_es"]["0.9900"]["var"]
            > result["terminal_loss_var_es"]["0.9900"]["var"])


@pytest.mark.parametrize("payload", [
    {"mode": "block_bootstrap", "returns_history": _history()["A"],
     "antithetic": True},
    {"mode": "gaussian", "sigma": -0.02},
    {"mode": "student_t", "sigma": 0.02, "degrees_of_freedom": 2},
    {"mode": "nope"},
    {"mode": "gaussian", "sigma": 0.02, "paths": 20000, "periods": 252},
    {"mode": "block_bootstrap", "returns_history": [0.01] * 10},
])
def test_monte_carlo_fails_closed(payload):
    with pytest.raises(ValueError):
        evaluate_monte_carlo(payload)


# --- System 48: Anomaly detection ------------------------------------

def test_anomaly_flags_planted_spikes_and_scores_labels():
    rng = random.Random(7)
    values = [rng.gauss(0, 1) for _ in range(100)]
    values[50] = 12.0
    values[80] = -11.0
    labels = [0] * 100
    labels[50] = labels[80] = 1
    result = evaluate_anomaly({
        "values": values, "labels": labels,
        "features": {"x": values,
                     "y": [v * 0.5 + rng.gauss(0, 0.3) for v in values]}})
    assert result["system"] == 48
    assert result["flagged_indexes"] == [50, 80]
    evaluation = result["label_evaluation"]
    assert evaluation["precision"] == 1.0
    assert evaluation["recall"] == 1.0
    assert evaluation["scope"] == "in_sample_on_supplied_labels_only"
    assert result["labelled_event_calibration_validated"] is False
    assert result["mahalanobis"]["flagged_indexes"] == [50, 80]
    assert result["mahalanobis"]["max_distance_index"] == 50


def test_anomaly_mad_zero_fallback_and_constant_fails_closed():
    values = [0.0] * 10 + [1.0] * 36 + [2.0] * 24 + [50.0]
    result = evaluate_anomaly({"values": values})
    assert result["robust_method"] == "median_iqr_fallback_mad_zero"
    assert 70 in result["flagged_indexes"]
    with pytest.raises(ValueError):
        evaluate_anomaly({"values": [1.0] * 40})


@pytest.mark.parametrize("payload", [
    {"values": [0.1] * 10},
    {"values": [float(i % 7) for i in range(40)], "threshold": 0},
    {"values": [float(i % 7) for i in range(40)], "labels": [0] * 39},
    {"values": [float(i % 7) for i in range(40)],
     "features": {"x": [1.0] * 40}},
    {"values": [float(i % 7) for i in range(40)], "ewma_alpha": 1.5},
])
def test_anomaly_fails_closed(payload):
    with pytest.raises(ValueError):
        evaluate_anomaly(payload)


def test_all_engines_paper_only():
    for result in (
            evaluate_portfolio_var({"returns_history": _history(),
                                    "weights": {"A": 0.6, "B": 0.4}}),
            evaluate_regime({"returns": [0.001 * math.sin(i)
                                         for i in range(120)]}),
            evaluate_monte_carlo({"mode": "gaussian", "sigma": 0.02,
                                  "paths": 200}),
            evaluate_anomaly({"values": [float(i % 9) for i in range(60)]})):
        assert result["paper_only"] is True
        assert result["live_trading_authorized"] is False
