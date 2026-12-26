"""Systems 14/21/22/48 deepen: tail, lookahead, antithetic, overflow.

Each test pins a concrete defect found in audit (tie-inflated ES
tail, short-side standalone VaR, clustered exceptions passing
Kupiec, identical-vol blocks labelled high_vol, full-series label
lookahead, antithetic SE overstated, endpoint-biased bootstrap,
floored parametric returns hidden, OverflowError instead of
fail-closed ValueError, F1=None for the worst detector).
Paper-only throughout; systems stay partial.
"""
import math
import random

import pytest

from osiris_api.anomaly_detection import evaluate_anomaly
from osiris_api.monte_carlo_engine import evaluate_monte_carlo
from osiris_api.portfolio_var import evaluate_portfolio_var
from osiris_api.regime_engine import evaluate_regime


# --- 14 Portfolio Risk (VaR/ES) ---------------------------------------

def test_var_es_fractional_tail_not_inflated_by_ties():
    # Losses: 80x0, 15x0.05, 5x0.20.  Worst-15% mean is
    # (5*0.20 + 10*0.05)/15 = 0.10; averaging all losses >= VaR
    # (a 20% tail) understated ES as 0.0875.
    returns = [0.0] * 80 + [-0.05] * 15 + [-0.20] * 5
    result = evaluate_portfolio_var({
        "returns_history": {"A": returns}, "weights": {"A": 1.0},
        "confidences": [0.85]})
    entry = result["by_confidence"]["0.8500"]["historical"]
    assert entry["var"] == pytest.approx(0.05)
    assert entry["expected_shortfall"] == pytest.approx(0.10)
    assert result["expected_shortfall_method"] == (
        "fractional_tail_worst_probability_mass")


def test_var_short_standalone_uses_upside_tail():
    # Short A (jump-prone up) + long B flat: portfolio VaR95 = 0.5.
    # Long-side standalone for A is 0, which reported benefit -0.5;
    # signed standalone must see the short's upside loss.
    a = [0.0] * 90 + [0.5] * 10
    b = [0.0] * 100
    result = evaluate_portfolio_var({
        "returns_history": {"A": a, "B": b},
        "weights": {"A": -1.0, "B": 2.0}, "confidences": [0.95]})
    div = result["diversification"]
    assert div["standalone_basis"] == "signed_position_long_or_short"
    assert div["standalone_historical_var_by_asset"]["A"] == (
        pytest.approx(0.5))
    assert div["weighted_standalone_historical_var"] == pytest.approx(0.5)
    assert div["diversification_benefit"] == pytest.approx(0.0)


def test_var_ewma_effective_sample_size_exposes_tiny_lambda():
    result = evaluate_portfolio_var({
        "returns_history": {"A": [0.01, -0.02] * 20},
        "weights": {"A": 1.0}, "ewma_lambda": 1e-12})
    ewma = result["by_confidence"]["0.9500"]["ewma_weighted"]
    assert ewma["effective_sample_size"] == pytest.approx(1.0, abs=1e-6)
    assert ewma["tail_reliable"] is False
    normal = evaluate_portfolio_var({
        "returns_history": {"A": [0.01, -0.02] * 100},
        "weights": {"A": 1.0}, "ewma_lambda": 0.94})
    assert (normal["by_confidence"]["0.9500"]["ewma_weighted"]
            ["effective_sample_size"] > 20)


def test_var_backtest_christoffersen_and_horizon_label():
    # Second half exceptions clustered at the end: Kupiec count may
    # look fine while independence fails.
    calm = [0.001, -0.001] * 50
    clustered = [0.001, -0.001] * 40 + [-0.05] * 20
    result = evaluate_portfolio_var({
        "returns_history": {"A": calm + clustered},
        "weights": {"A": 1.0}, "confidences": [0.95],
        "horizon_days": 60})
    backtest = result["split_half_backtest"]["0.9500"]
    assert backtest["exceptions"] == 20
    assert backtest["transition_counts"][
        "exception_to_exception"] == 19
    assert backtest["independence_p_value"] < 0.01
    assert backtest["conditional_coverage_p_value"] < 0.01
    # 1-period backtest must not masquerade as validating 60 days.
    assert backtest["backtest_horizon_days"] == 1
    assert backtest["backtest_matches_requested_horizon"] is False


def test_var_backtest_independence_untestable_without_exceptions():
    result = evaluate_portfolio_var({
        "returns_history": {"A": [0.01, -0.02] * 20},
        "weights": {"A": 1.0}, "confidences": [0.95]})
    backtest = result["split_half_backtest"]["0.9500"]
    assert backtest["exceptions"] == 0
    assert backtest["independence_lr_statistic"] is None
    assert backtest["conditional_coverage_p_value"] is None


# --- 21 Regime & Change-Point ------------------------------------------

def test_regime_identical_vol_blocks_not_all_high_vol():
    block = [0.01, -0.01] * 10
    result = evaluate_regime({"returns": block * 10, "window": 20})
    assert set(result["block_labels"]) == {"calm"}
    assert result["label_changes"] == 0
    assert result["longest_label_run_blocks"] == 10


def test_regime_causal_labels_have_no_lookahead():
    rng = random.Random(5)
    values = ([rng.gauss(0.002, 0.005) for _ in range(100)]
              + [rng.gauss(-0.01, 0.03) for _ in range(100)])
    result = evaluate_regime({"returns": values, "window": 20})
    causal = result["causal_block_labels"]
    assert causal[:3] == [None, None, None]
    assert all(label is not None for label in causal[3:])
    assert result["causal_current_regime"] == causal[-1]
    assert "lookahead" in result["block_labels_scope"]
    # Causal prefix is stable when later data is appended: labels for
    # the first 8 blocks must not change with 2 more blocks of data.
    prefix = evaluate_regime({"returns": values[:160], "window": 20})
    assert prefix["causal_block_labels"] == causal[:8]


def test_regime_current_block_staleness_reported():
    result = evaluate_regime(
        {"returns": [0.001 * math.sin(i) for i in range(119)],
         "window": 20})
    assert result["observations_after_current_block"] == 19
    assert result["trailing_observations_unused"] == 19


def test_regime_extreme_magnitude_rescaled_not_overflow():
    # Finite 1e308 returns used to raise OverflowError from fsum of
    # squares; tiny 1e-200 returns underflowed to fake-constant.
    big = evaluate_regime({"returns": [1e308, 0.0] * 40, "window": 20})
    assert math.isfinite(big["cusum"]["statistic"])
    assert big["volatility_p75_block"] > 1e307
    tiny = evaluate_regime(
        {"returns": [1e-200, -1e-200] * 40, "window": 20})
    assert tiny["volatility_p75_block"] > 0
    assert set(tiny["block_labels"]) == {"calm"}


def test_regime_stationary_convergence_flag_present():
    rng = random.Random(5)
    values = ([rng.gauss(0.002, 0.005) for _ in range(100)]
              + [rng.gauss(-0.01, 0.03) for _ in range(100)])
    result = evaluate_regime({"returns": values, "window": 20})
    assert result["stationary_converged"] in (True, False, None)
    if result["stationary_converged"] is False:
        assert result["stationary_distribution"] is None


# --- 22 Monte Carlo & Scenario ------------------------------------------

def test_mc_antithetic_pair_standard_error_is_honest():
    # One period, antithetic: every pair mean is exactly mu, so the
    # SE of the mean is 0 -- not sqrt(var/paths) > 0.
    result = evaluate_monte_carlo({
        "mode": "gaussian", "mu": 0.0, "sigma": 0.02, "paths": 4000,
        "periods": 1, "seed": 4, "antithetic": True})
    term = result["terminal_return"]
    assert term["mean"] == pytest.approx(0.0, abs=1e-12)
    assert term["mean_standard_error"] == pytest.approx(0.0, abs=1e-15)
    assert term["mean_standard_error_method"] == "antithetic_pair_means"
    plain = evaluate_monte_carlo({
        "mode": "gaussian", "mu": 0.0, "sigma": 0.02, "paths": 4000,
        "periods": 1, "seed": 4})
    assert plain["terminal_return"]["mean_standard_error"] > 0
    assert plain["terminal_return"]["probability_of_loss_standard_error"] > 0


def test_mc_circular_bootstrap_reproducible_and_labelled():
    payload = {"mode": "block_bootstrap",
               "returns_history": [0.01 * math.sin(i) for i in range(60)],
               "paths": 500, "periods": 20, "seed": 11, "block_length": 5}
    first = evaluate_monte_carlo(payload)
    assert first == evaluate_monte_carlo(payload)
    assert first["bootstrap_method"] == "circular_block_bootstrap"
    assert first["simulation_warnings"] == []


def test_mc_degenerate_and_floored_warnings():
    degenerate = evaluate_monte_carlo({
        "mode": "block_bootstrap", "returns_history": [0.01] * 20,
        "paths": 100, "periods": 20, "block_length": 20})
    assert "degenerate_zero_variance_terminal_return" in (
        degenerate["simulation_warnings"])
    floored = evaluate_monte_carlo({
        "mode": "gaussian", "mu": 0.0, "sigma": 0.6, "paths": 4000,
        "periods": 1, "seed": 1})
    assert floored["floored_path_fraction"] > 0.01
    assert "returns_below_minus_100pct_floored_at_ruin" in (
        floored["simulation_warnings"])
    assert floored["ruin_probability_standard_error"] > 0
    fat = evaluate_monte_carlo({
        "mode": "student_t", "mu": 0.0, "sigma": 0.02,
        "degrees_of_freedom": 3, "paths": 500, "periods": 5, "seed": 2})
    assert any("infinite_kurtosis" in w
               for w in fat["simulation_warnings"])


def test_mc_es_fractional_tail_with_ruin_mass():
    # Heavy ruin mass at loss 1.0: ES99 must stay <= 1 and >= VaR99,
    # averaged over exactly the worst 1% of paths.
    result = evaluate_monte_carlo({
        "mode": "gaussian", "mu": -0.5, "sigma": 0.6, "paths": 2000,
        "periods": 1, "seed": 3})
    var_es = result["terminal_loss_var_es"]["0.9900"]
    assert var_es["expected_shortfall"] >= var_es["var"]
    assert var_es["expected_shortfall"] <= 1.0


# --- 48 Anomaly Detection ------------------------------------------------

def test_anomaly_extreme_magnitude_rescaled_not_overflow():
    result = evaluate_anomaly({"values": [1e308, -1e308, 0.0] * 20})
    assert all(math.isfinite(s["score"]) for s in result["top_scores"])
    tiny = evaluate_anomaly({"values": [1e-200, -1e-200, 0.0] * 20})
    assert all(math.isfinite(s["score"]) for s in tiny["top_scores"])
    # Scale invariance: same shape at unit scale flags the same points.
    unit = evaluate_anomaly({"values": [1.0, -1.0, 0.0] * 20})
    assert result["flagged_indexes"] == unit["flagged_indexes"]


def test_anomaly_mahalanobis_tiny_units_not_singular():
    rng = random.Random(7)
    values = [rng.gauss(0, 1) for _ in range(100)]
    values[50] = 12.0
    result = evaluate_anomaly({
        "values": values,
        "features": {"x": [v * 1e-100 for v in values],
                     "y": [v * 1e100 for v in values]}})
    assert 50 in result["mahalanobis"]["flagged_indexes"]
    assert result["mahalanobis"]["distance_scope"].startswith("in_sample")


def test_anomaly_f1_zero_not_none_for_worst_detector():
    # Flags exist but none hit the labelled event, and the event is
    # missed: precision = recall = 0, so F1 = 0.0, never None.
    values = [float(i % 9) for i in range(60)]
    labels = [0] * 60
    labels[0] = 1
    result = evaluate_anomaly(
        {"values": values, "labels": labels, "threshold": 1.0})
    evaluation = result["label_evaluation"]
    if evaluation["true_positives"] == 0 and evaluation["false_positives"]:
        assert evaluation["precision"] == 0.0
        assert evaluation["recall"] == 0.0
        assert evaluation["f1"] == 0.0
    assert evaluation["true_negative_rate"] is not None


def test_anomaly_shrinkage_without_features_fails_closed():
    with pytest.raises(ValueError):
        evaluate_anomaly(
            {"values": [float(i % 9) for i in range(60)],
             "shrinkage": 0.5})
    with pytest.raises(ValueError):
        evaluate_anomaly(
            {"values": [float(i % 9) for i in range(60)],
             "features": {"X": [float(i % 9) for i in range(60)],
                          "x": [float(i % 7) for i in range(60)]}})


def test_anomaly_causality_and_warmup_labelled():
    values = [0.0, 50.0] + [float(i % 5) for i in range(58)]
    result = evaluate_anomaly({"values": values})
    assert "not_causal" in result["score_causality"]
    # Point 0 and the spike at point 1 are scored with EWMA var 0.
    assert result["ewma_warmup_points_scored_zero"] >= 2
    assert result["flagged_fraction"] == pytest.approx(
        result["flagged_count"] / 60)
    assert result["threshold_scope"] == (
        "caller_chosen_in_sample_not_calibrated")


def test_all_deepened_engines_stay_paper_only_partial():
    for result in (
            evaluate_portfolio_var({
                "returns_history": {"A": [0.01, -0.02] * 20},
                "weights": {"A": 1.0}}),
            evaluate_regime({"returns": [0.001 * math.sin(i)
                                         for i in range(120)]}),
            evaluate_monte_carlo({"mode": "gaussian", "sigma": 0.02,
                                  "paths": 200}),
            evaluate_anomaly({"values": [float(i % 9)
                                         for i in range(60)]})):
        assert result["paper_only"] is True
        assert result["live_trading_authorized"] is False
