"""Slice D: research_lab overflow/domain fail-closed regressions.

Extreme-but-finite inputs previously crashed (OverflowError/
ZeroDivisionError), returned inf/NaN, or silently wrong numbers
(huge-vol Black-Scholes price 0, causal inf effect read as
no_effect_detected).  Paper/research only.
"""
import math

import pytest

from osiris_api.research_lab import causal, derivatives as d
from osiris_api.research_lab import liquidity_score, strategy_capacity


def test_derivatives_extreme_inputs_fail_closed_not_crash():
    for args in [(1e308, 1e-308, 1, 0, 0.2), (100, 100, 1e308, 1, 0.2),
                 (100, 100, 1000, 10, 0.0), (100, 100, 1000, -10, 0.2),
                 (100, 100, 1, 0, 1e308), (100, 100, 1, 0, 5.1),
                 (100, 100, 101, 0, 0.2), (100, 100, 1, 1.1, 0.2)]:
        with pytest.raises(ValueError):
            d.price_and_greeks(*args)
    with pytest.raises(ValueError):
        d.implied_vol(10, 100, 100, 1000, -10)
    with pytest.raises(ValueError):
        d.put_call_parity_residual(100, 100, 1000, -10)


def test_derivatives_tiny_vol_sqrt_underflow_is_deterministic_limit():
    out = d.price_and_greeks(100, 100, 1e-308, 0, 1e-308)
    assert out["price"] == pytest.approx(0.0, abs=1e-6)
    assert all(math.isfinite(out[k]) for k in
               ("price", "delta", "gamma", "vega", "theta", "rho"))


def test_derivatives_in_domain_still_prices():
    out = d.price_and_greeks(100, 100, 1, 0.05, 5.0)
    assert 0 < out["price"] <= 100
    assert d.price_and_greeks(100, 100, 100, 1.0, 0.2)["price"] >= 0


def test_causal_overflow_effect_not_inf_verdict():
    # fmean: same-sign extremes give a finite, correct effect.
    out = causal.estimate_effect([1e308, 1e308], [0, 0])
    assert out["effect"] == 1e308
    with pytest.raises(ValueError):
        causal.estimate_effect([1e308, 1e308], [-1e308, -1e308])
    with pytest.raises(ValueError):
        causal.estimate_effect([1, 2], [1, 2],
                               placebo_treated=[1e308, 1e308],
                               placebo_control=[-1e308, -1e308])


def test_causal_work_bounds():
    with pytest.raises(ValueError):
        causal.estimate_effect([1, 2], [1, 2], permutations=10 ** 9)
    with pytest.raises(ValueError):
        causal.estimate_effect([1.0] * 100_001, [1.0, 2.0])
    with pytest.raises(ValueError):
        causal.estimate_effect([1, 2], [1, 2], seed="7")
    # Placebo permutation work is budgeted too.
    big = list(range(5000))
    with pytest.raises(ValueError):
        causal.estimate_effect([1, 2], [1, 2], placebo_treated=big,
                               placebo_control=big, permutations=99_999)


def test_liquidity_amihud_median_overflow_fails_closed():
    obs = [{"traded_value": 1.0, "absolute_return": 1.7e308,
            "spread_bps": 1, "displayed_depth_value": 1}] * 2
    with pytest.raises(ValueError):
        liquidity_score.evaluate_liquidity(obs, order_value=1)


def _inst(**kw):
    base = {"instrument": "X", "weight": 1.0, "adv_notional": 1e6,
            "volatility_bps": 0, "spread_bps": 1.6e308,
            "participation_limit": 0.5, "horizon_days": 1}
    base.update(kw)
    return [base]


def test_capacity_net_alpha_overflow_fails_closed():
    with pytest.raises(ValueError):
        strategy_capacity.strategy_capacity(
            _inst(), current_aum=0, gross_alpha_bps=-1e308,
            impact_coefficient=0, min_net_alpha_bps=0)


def test_capacity_participation_overflow_named():
    with pytest.raises(ValueError, match="participation"):
        strategy_capacity.strategy_capacity(
            _inst(adv_notional=1e-308, spread_bps=0), current_aum=1e308,
            gross_alpha_bps=10, impact_coefficient=0, min_net_alpha_bps=0)


def test_capacity_unbounded_alpha_still_bounded_by_participation():
    out = strategy_capacity.strategy_capacity(
        _inst(spread_bps=0, volatility_bps=1e-308), current_aum=0,
        gross_alpha_bps=1e308, impact_coefficient=1,
        min_net_alpha_bps=-1e308)
    assert out["alpha_capacity_aum"] is None
    assert out["recommended_max_aum"] == out["capacity_aum"]
    assert out["live_trading_authorized"] is False
