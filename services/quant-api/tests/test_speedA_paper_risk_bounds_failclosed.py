"""Speed slice A: freshness/coercion/bounds fail-closed regressions (paper-only)."""
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from osiris_api.paper_execution_gate import PaperOrderContext, authorize_paper_order
from osiris_api.paper_observation_bridge import (
    PaperBridgeRefused,
    _reference_price,
    evaluate_stored_observation,
)
from osiris_api.portfolio_optimization import estimate_covariance, optimize_portfolio
from osiris_api.portfolio_var import evaluate_portfolio_var

BASE = PaperOrderContext(
    quantity=2, price=100, current_position_notional=0, daily_pnl=0,
    observation_time_ms=1000, decision_time_ms=1200, model_approved=True,
    feed_authenticated=True, feed_entitled=True, kill_switch_active=False,
    symbol="BTC", current_gross_exposure=0,
)


def test_huge_max_feed_age_cannot_disable_staleness():
    # A year-33658-scale age budget made any stale feed "fresh".
    stale = replace(BASE, decision_time_ms=10**12, max_feed_age_ms=10**15)
    assert authorize_paper_order(stale) == (False, "invalid_feed_timestamp")
    assert authorize_paper_order(replace(BASE, max_feed_age_ms=86_400_001)) == (
        False, "invalid_feed_timestamp")


@pytest.mark.parametrize("value", ["1_000", " 1e3 ", "1e3", "+100", "0100", "inf", True, None, [1]])
def test_reference_price_rejects_coerced_types(value):
    with pytest.raises(PaperBridgeRefused, match="price_invalid"):
        _reference_price({"last": value})


def test_reference_price_accepts_plain_numbers():
    assert _reference_price({"last": 101}) == 101.0
    assert _reference_price({"last": 101.25, "price": 101.25}) == 101.25
    # Canonical decimal string is the receipt path's stored contract.
    assert _reference_price({"last": "100"}) == 100.0


def test_bridge_freshness_bounds_and_provider_coercion(monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_INTENT_ENABLED", "1")
    # Bounds/providers are validated before any store access.
    kwargs = dict(record_key="BTC-USD:" + "0" * 32, source="p2p:x",
                  signals=[0.0, 1.0], asset_returns=[0.0, 0.01], quantity=1.0,
                  now=datetime(2026, 11, 7, tzinfo=timezone.utc))
    with pytest.raises(PaperBridgeRefused, match="invalid_freshness_bounds"):
        evaluate_stored_observation(None, allowed_providers={"x"},
                                    max_age_seconds=1e12, **kwargs)
    with pytest.raises(PaperBridgeRefused, match="invalid_freshness_bounds"):
        evaluate_stored_observation(None, allowed_providers={"x"},
                                    max_future_skew_seconds=1e12, **kwargs)
    # A bare string is not a provider set; 123 must not coerce to "123".
    for providers in ("x", {123}, [None]):
        with pytest.raises(PaperBridgeRefused, match="invalid_allowed_providers"):
            evaluate_stored_observation(None, allowed_providers=providers, **kwargs)


def test_covariance_history_rejects_return_below_minus_100pct():
    with pytest.raises(ValueError, match="-100%"):
        estimate_covariance({"A": [-5.0, 0.1, 0.2], "B": [0.01, 0.02, 0.03]})


def test_optimize_rejects_absurd_current_weights_and_estimates():
    base = {"expected_returns": {"A": 0.1, "B": 0.0},
            "covariance": {"A": {"A": 0.01, "B": 0.0}, "B": {"A": 0.0, "B": 0.01}}}
    with pytest.raises(ValueError, match="current_weights"):
        optimize_portfolio({**base, "current_weights": {"A": 100.0, "B": -99.0}})
    with pytest.raises(ValueError, match="expected_returns"):
        optimize_portfolio({**base, "expected_returns": {"A": 1e6, "B": 0.0}})
    with pytest.raises(ValueError, match="covariance"):
        optimize_portfolio({**base, "covariance": {
            "A": {"A": 1e308, "B": 0.0}, "B": {"A": 0.0, "B": 1e308}}})


def test_var_rejects_absurd_leverage_weights():
    hist = {"A": [0.01] * 20, "B": [-0.01] * 20}
    with pytest.raises(ValueError, match="weights"):
        evaluate_portfolio_var(
            {"returns_history": hist, "weights": {"A": 1e6, "B": 1.0 - 1e6}})
    ok = evaluate_portfolio_var(
        {"returns_history": hist, "weights": {"A": 1.5, "B": -0.5}})
    assert ok["gross_exposure"] == 2.0
    assert ok["live_trading_authorized"] is False
