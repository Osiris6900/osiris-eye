"""Regression tests: #389 TCA, #391 signals, #394 shadow, #396 liquidity.

Also covers the research_lab package import break (missing ``Dict`` imports
made ``osiris_api.main`` unimportable on dd818e4).
"""
import math

import pytest

from osiris_api.prod_services import (
    liquidity_service, shadow_service, signal_service, tca_service)
from osiris_api.research_lab import liquidity, shadow, signals, tca


def test_research_lab_package_imports():
    import osiris_api.research_lab.router  # noqa: F401
    import osiris_api.prod_services.router  # noqa: F401


def test_liquidity_cache_hit_same_shape_and_flag():
    liquidity_service._cache.clear()
    first = liquidity_service.amihud_with_cache([0.02, -0.01], [100.0, 50.0])
    second = liquidity_service.amihud_with_cache([0.02, -0.01], [100.0, 50.0])
    assert first["cached"] is False and second["cached"] is True
    assert isinstance(second, dict) and second["amihud"] == first["amihud"]
    assert second["live_trading_authorized"] is False


@pytest.mark.parametrize("returns,volumes", [
    ([], []), ([0.01], [100.0, 200.0]), ([0.01], [0.0]),
    ([math.nan], [100.0]), ([0.01], [-5.0]), ([0.01], [math.inf]),
])
def test_liquidity_fails_closed(returns, volumes):
    with pytest.raises(ValueError):
        liquidity_service.amihud_with_cache(returns, volumes)
    with pytest.raises(ValueError):
        liquidity.amihud(returns, volumes)


def test_shadow_uses_best_levels_regardless_of_order():
    out = shadow_service.shadow_with_book(
        "buy", 2, {"asks": [105.0, 99.5, 101.0], "bids": [97.0, 99.0]})
    assert out["best_ask"] == 99.5 and out["best_bid"] == 99.0
    assert out["fill_price"] > 99.5 and out["routed"] is False
    sell = shadow_service.shadow_with_book(
        "sell", 1, {"asks": [101.0], "bids": [97.0, 100.0]})
    assert sell["reference_price"] == 100.0 and sell["fill_price"] < 100.0


@pytest.mark.parametrize("side,qty,book", [
    ("hold", 1, {"asks": [101.0], "bids": [99.0]}),
    ("buy", 0, {"asks": [101.0], "bids": [99.0]}),
    ("buy", -1, {"asks": [101.0], "bids": [99.0]}),
    ("buy", 1, {"asks": [], "bids": [99.0]}),
    ("sell", 1, {"asks": [101.0], "bids": []}),
    ("buy", 1, {"asks": [99.0], "bids": [100.0]}),   # crossed
    ("buy", 1, {"asks": [math.nan], "bids": [99.0]}),
    ("buy", 1, {"asks": [-101.0], "bids": [99.0]}),
])
def test_shadow_fails_closed(side, qty, book):
    with pytest.raises(ValueError):
        shadow_service.shadow_with_book(side, qty, book)


def test_shadow_research_rejects_negative_bps_and_nan():
    with pytest.raises(ValueError):
        shadow.shadow_fill("buy", 1, 100, slippage_bps=-1)
    with pytest.raises(ValueError):
        shadow.shadow_fill("buy", math.nan, 100)


def test_signal_decision_is_not_routed():
    out = signal_service.route_signals([{"direction": 1, "confidence": 0.9}], "s1")
    assert out["action"] == "buy" and out["routed"] is False
    assert out["live_trading_authorized"] is False
    tie = signal_service.route_signals(
        [{"direction": 1, "confidence": 0.5}, {"direction": -1, "confidence": 0.5}], "s1")
    assert tie["action"] == "abstain" and tie["net"] == 0.0
    zero = signal_service.route_signals([{"direction": 1, "confidence": 0.0}], "s1")
    assert zero["action"] == "abstain"


@pytest.mark.parametrize("bad", [
    [], [{"direction": 2}], [{"direction": 1, "confidence": 1.5}],
    [{"direction": 1, "confidence": math.nan}], [{"confidence": 0.5}],
])
def test_signals_fail_closed(bad):
    with pytest.raises(ValueError):
        signal_service.route_signals(bad, "s1")
    with pytest.raises(ValueError):
        signals.resolve(bad)


@pytest.mark.parametrize("args", [
    (0, 1000, 0.02), (-5, 1000, 0.02), (10, 0, 0.02),
    (10, 1000, -0.02), (10, 1000, math.nan), (math.inf, 1000, 0.02),
])
def test_tca_fails_closed(args):
    with pytest.raises(ValueError):
        tca_service.tca_calibrated(*args)
    with pytest.raises(ValueError):
        tca.estimate(args[0], args[1], args[2], 100.0)


def test_tca_estimate_components():
    out = tca.estimate(1000, 100000, 0.02, 100.0)
    assert out["participation"] == pytest.approx(0.01)
    assert out["estimated_cost"] > 0 and out["live_trading_authorized"] is False
