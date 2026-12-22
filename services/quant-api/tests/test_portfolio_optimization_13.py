"""System 13: covariance, constraints, transaction-cost-aware optimizer."""
import pytest

from osiris_api.portfolio_optimization import estimate_covariance, optimize_portfolio

HISTORY = {"A": [0.01, -0.02, 0.03, 0.0, 0.02, -0.01],
           "B": [0.005, -0.01, 0.015, 0.001, 0.01, -0.005]}


def test_covariance_shrinkage_and_labels():
    est = estimate_covariance(HISTORY, shrinkage=0.5)
    assert est["system"] == 13 and est["live_trading_authorized"] is False
    assert est["estimates_calibrated"] is False
    assert est["covariance"]["A"]["B"] == pytest.approx(est["covariance"]["B"]["A"])
    full = estimate_covariance(HISTORY, shrinkage=1.0)
    assert full["covariance"]["A"]["B"] == 0.0
    with pytest.raises(ValueError):
        estimate_covariance(HISTORY, shrinkage=True)
    with pytest.raises(ValueError):
        estimate_covariance({"A": [0.01, float("nan"), 0.02]})


def test_optimizer_respects_bounds_and_costs_damp_turnover():
    payload = {"expected_returns": {"A": 0.10, "B": 0.02},
               "returns_history": HISTORY, "risk_aversion": 2.0,
               "bounds": {"A": [0.0, 0.6], "B": [0.0, 1.0]},
               "current_weights": {"A": 0.0, "B": 1.0}}
    free = optimize_portfolio(payload)
    assert free["constraints_satisfied"] is True
    assert sum(free["weights"].values()) == pytest.approx(1.0)
    assert free["weights"]["A"] <= 0.6 + 1e-9
    costly = optimize_portfolio({**payload, "transaction_cost_bps": 500.0})
    assert costly["turnover"] < free["turnover"]
    assert costly["estimated_transaction_cost_bps"] == pytest.approx(
        costly["turnover"] * 500.0)
    assert costly["proposal_only"] is True


def test_optimizer_fails_closed():
    base = {"expected_returns": {"A": 0.1, "B": 0.02}}
    with pytest.raises(ValueError):  # non-PSD covariance
        optimize_portfolio({**base, "covariance": {
            "A": {"A": 0.01, "B": 0.05}, "B": {"A": 0.05, "B": 0.01}}})
    with pytest.raises(ValueError):  # asymmetric
        optimize_portfolio({**base, "covariance": {
            "A": {"A": 0.01, "B": 0.001}, "B": {"A": 0.002, "B": 0.01}}})
    with pytest.raises(ValueError):  # infeasible bounds
        optimize_portfolio({**base, "returns_history": HISTORY,
                            "bounds": {"A": [0.8, 1.0], "B": [0.8, 1.0]}})
    with pytest.raises(ValueError):  # bool is not a number
        optimize_portfolio({"expected_returns": {"A": True, "B": 0.02},
                            "returns_history": HISTORY})
    with pytest.raises(ValueError):  # inf cost
        optimize_portfolio({**base, "returns_history": HISTORY,
                            "transaction_cost_bps": float("inf")})
