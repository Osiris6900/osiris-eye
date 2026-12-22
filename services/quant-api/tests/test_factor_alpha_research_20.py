"""System 20: dedicated factor-analysis module."""
import pytest

from osiris_api.factor_alpha_research import (
    cross_sectional_factor,
    evaluate_factor_alpha,
    factor_regression,
)

MARKET = [0.01, -0.02, 0.03, 0.005, -0.01, 0.02, -0.015, 0.025, 0.0, 0.012]
ASSET = [0.001 + 1.5 * m for m in MARKET]  # exact alpha/beta by construction


def test_regression_recovers_alpha_beta():
    out = factor_regression({"asset_returns": ASSET,
                             "factor_returns": {"market": MARKET}})
    assert out["system"] == 20 and out["validated_alpha"] is False
    assert out["alpha_per_period"] == pytest.approx(0.001, abs=1e-9)
    assert out["betas"]["market"] == pytest.approx(1.5, abs=1e-9)
    assert out["r_squared"] == pytest.approx(1.0, abs=1e-9)
    assert out["factor_ic"]["market"] == pytest.approx(1.0)


def test_cross_sectional_ic_and_cost_aware_spread():
    assets = {f"A{i}": float(i) for i in range(10)}
    forward = {f"A{i}": i * 0.01 for i in range(10)}
    out = cross_sectional_factor({"exposures": assets, "forward_returns": forward,
                                  "transaction_cost_bps": 10.0})
    assert out["information_coefficient"] == pytest.approx(1.0)
    assert out["rank_information_coefficient"] == pytest.approx(1.0)
    assert out["quintile_long_short_gross"] == pytest.approx(0.08)
    assert out["quintile_long_short_net_of_costs"] == pytest.approx(0.078)
    assert out["validated_alpha"] is False


def test_factor_fails_closed():
    with pytest.raises(ValueError):  # collinear factors
        factor_regression({"asset_returns": ASSET, "factor_returns": {
            "m1": MARKET, "m2": [2 * m for m in MARKET]}})
    with pytest.raises(ValueError):  # NaN
        factor_regression({"asset_returns": [float("nan")] * 10,
                           "factor_returns": {"market": MARKET}})
    with pytest.raises(ValueError):  # too few assets
        cross_sectional_factor({"exposures": {"A": 1.0},
                                "forward_returns": {"A": 0.01}})
    with pytest.raises(ValueError):
        evaluate_factor_alpha({})
