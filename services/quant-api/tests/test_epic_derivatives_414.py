"""#414 derivatives slice: known Black-Scholes values, parity, expiry, IV."""
import math

import pytest

from osiris_api.research_lab import derivatives as d


def test_atm_known_value():
    # S=K=100, T=1, r=5%, sigma=20%: textbook call ~10.4506, put ~5.5735.
    call = d.price_and_greeks(100, 100, 1, 0.05, 0.20, kind="call")
    put = d.price_and_greeks(100, 100, 1, 0.05, 0.20, kind="put")
    assert call["price"] == pytest.approx(10.4506, abs=1e-3)
    assert put["price"] == pytest.approx(5.5735, abs=1e-3)
    assert 0.63 < call["delta"] < 0.64
    assert -0.37 < put["delta"] < -0.36
    assert call["gamma"] > 0 and call["vega"] > 0 and call["theta"] < 0
    assert call["live_trading_authorized"] is False


def test_put_call_parity_with_dividends():
    for vol in (0.05, 0.2, 0.8):
        assert abs(d.put_call_parity_residual(
            120, 90, 0.5, 0.03, dividend_yield=0.02, vol=vol)) < 1e-9


def test_expiry_is_intrinsic():
    out = d.price_and_greeks(110, 100, 0, 0.05, 0.2, kind="call")
    assert out["price"] == 10.0 and out["delta"] == 1.0 and out["expired"]
    assert d.expiration_payoff(90, 100, "put") == 10.0
    assert d.expiration_payoff(90, 100, "call") == 0.0


def test_zero_vol_is_discounted_forward_intrinsic():
    out = d.price_and_greeks(100, 100, 1, 0.05, 0.0, kind="call")
    expected = math.exp(-0.05) * (100 * math.exp(0.05) - 100)
    assert out["price"] == pytest.approx(expected)
    assert out["gamma"] == 0.0


def test_implied_vol_round_trip_and_bounds():
    price = d.price_and_greeks(100, 105, 0.75, 0.04, 0.33,
                               kind="put")["price"]
    out = d.implied_vol(price, 100, 105, 0.75, 0.04, kind="put")
    assert out["pass"] and out["implied_vol"] == pytest.approx(0.33,
                                                               abs=1e-6)
    # Above the spot bound / below intrinsic: refuse, never extrapolate.
    assert not d.implied_vol(101, 100, 100, 1, 0.05)["pass"]
    assert not d.implied_vol(0.0, 150, 100, 1, 0.05)["pass"]


def test_invalid_inputs_raise():
    for args in [(-1, 100, 1, 0.05, 0.2), (100, 0, 1, 0.05, 0.2),
                 (100, 100, -1, 0.05, 0.2), (100, 100, 1, 0.05, -0.2),
                 (100, 100, 1, float("nan"), 0.2),
                 (True, 100, 1, 0.05, 0.2)]:
        with pytest.raises(ValueError):
            d.price_and_greeks(*args)
    with pytest.raises(ValueError):
        d.price_and_greeks(100, 100, 1, 0.05, 0.2, kind="straddle")
    with pytest.raises(ValueError):
        d.implied_vol(1.0, 100, 100, 0, 0.05)
