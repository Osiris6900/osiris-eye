"""#414 Derivatives slice — Black-Scholes pricing, Greeks, implied vol.

Pure deterministic mathematics on caller-supplied (synthetic/research)
inputs: European options with continuous dividend yield.  No market data
is fetched, no contract is traded, and invalid inputs raise rather than
returning a plausible-looking number (fail-closed).  Expiry (T=0) settles
to intrinsic value; implied volatility refuses prices outside the
no-arbitrage bounds instead of extrapolating.
"""
import math
from typing import Dict

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



_SQRT2 = math.sqrt(2.0)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _validate(spot, strike, years, rate, vol, dividend_yield, kind):
    for name, value in (("spot", spot), ("strike", strike),
                        ("years", years), ("rate", rate), ("vol", vol),
                        ("dividend_yield", dividend_yield)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not _finite(value):
            raise ValueError(f"{name} must be a finite number")
    # Domain matches the only production caller (options_chain) and the
    # implied-vol search ceiling: outside it exp()/log() overflowed to
    # inf/NaN or crashed instead of failing closed, and vol >> 5 gave a
    # silently wrong price (d1 overflow) rather than an error.
    if not 1e-12 <= spot <= 1e12 or not 1e-12 <= strike <= 1e12:
        raise ValueError("spot and strike must be in [1e-12, 1e12]")
    if not 0 <= years <= 100:
        raise ValueError("years to expiry must be in [0, 100]")
    if not -1.0 <= rate <= 1.0 or not -1.0 <= dividend_yield <= 1.0:
        raise ValueError("rate and dividend_yield must be in [-1, 1]")
    if not 0 <= vol <= 5.0:
        raise ValueError("vol must be in [0, 5]")
    if kind not in ("call", "put"):
        raise ValueError("kind must be 'call' or 'put'")


def expiration_payoff(spot, strike, kind) -> float:
    """Intrinsic value at expiry (per unit of underlying)."""
    _validate(spot, strike, 0.0, 0.0, 0.0, 0.0, kind)
    return max(spot - strike, 0.0) if kind == "call" \
        else max(strike - spot, 0.0)


def price_and_greeks(spot, strike, years, rate, vol,
                     dividend_yield=0.0, kind="call") -> Dict:
    """Black-Scholes price and Greeks (vega/rho per 1.00, theta per year)."""
    _validate(spot, strike, years, rate, vol, dividend_yield, kind)
    spot, strike, years, rate, vol, q = (float(spot), float(strike),
                                         float(years), float(rate),
                                         float(vol), float(dividend_yield))
    sign = 1.0 if kind == "call" else -1.0
    if years == 0.0:
        intrinsic = expiration_payoff(spot, strike, kind)
        delta = sign * (1.0 if intrinsic > 0 else 0.0)
        return {"price": intrinsic, "delta": delta, "gamma": 0.0,
                "vega": 0.0, "theta": 0.0, "rho": 0.0, "kind": kind,
                "expired": True, "live_execution": False,
                "live_trading_authorized": False}
    if vol == 0.0 or vol * math.sqrt(years) == 0.0:
        # Deterministic forward (also the vol*sqrt(T) underflow limit): discounted intrinsic of the forward price.
        forward = spot * math.exp((rate - q) * years)
        price = math.exp(-rate * years) * expiration_payoff(
            forward, strike, kind)
        in_money = (forward > strike) if kind == "call" \
            else (forward < strike)
        delta = sign * math.exp(-q * years) if in_money else 0.0
        # Theta/rho are NOT zero in the deterministic limit: an in-the-
        # money contract is sign*(S e^{-qT} - K e^{-rT}), whose time and
        # rate derivatives are the vol->0 limits of the general Greeks.
        # Reporting 0 masked real carry/rate exposure. At the exact
        # forward==strike kink the derivatives are one-sided; 0 is the
        # documented subgradient choice there (and out of the money).
        if in_money:
            theta = sign * (q * spot * math.exp(-q * years)
                            - rate * strike * math.exp(-rate * years))
            rho = sign * strike * years * math.exp(-rate * years)
        else:
            theta = rho = 0.0
        if not all(math.isfinite(v) for v in (price, delta, theta, rho)):
            raise ValueError("derivatives result is not finite")
        return {"price": price, "delta": delta, "gamma": 0.0, "vega": 0.0,
                "theta": theta, "rho": rho, "kind": kind, "expired": False,
                "live_execution": False, "live_trading_authorized": False}

    sqrt_t = math.sqrt(years)
    d1 = ((math.log(spot) - math.log(strike))
          + (rate - q + 0.5 * vol * vol) * years) / (vol * sqrt_t)
    d2 = d1 - vol * sqrt_t
    disc_q, disc_r = math.exp(-q * years), math.exp(-rate * years)
    price = sign * (spot * disc_q * _norm_cdf(sign * d1)
                    - strike * disc_r * _norm_cdf(sign * d2))
    delta = sign * disc_q * _norm_cdf(sign * d1)
    gamma = disc_q * _norm_pdf(d1) / (spot * vol * sqrt_t)
    vega = spot * disc_q * _norm_pdf(d1) * sqrt_t
    theta = (-(spot * disc_q * _norm_pdf(d1) * vol) / (2.0 * sqrt_t)
             - sign * rate * strike * disc_r * _norm_cdf(sign * d2)
             + sign * q * spot * disc_q * _norm_cdf(sign * d1))
    rho = sign * strike * years * disc_r * _norm_cdf(sign * d2)
    if not all(math.isfinite(v) for v in
               (price, delta, gamma, vega, theta, rho)):
        raise ValueError("derivatives result is not finite")
    return {"price": price, "delta": delta, "gamma": gamma, "vega": vega,
            "theta": theta, "rho": rho, "kind": kind, "expired": False,
            "live_execution": False, "live_trading_authorized": False}


def put_call_parity_residual(spot, strike, years, rate,
                             dividend_yield=0.0, vol=0.2) -> float:
    """C - P - (S e^{-qT} - K e^{-rT}); zero (to float error) if consistent."""
    call = price_and_greeks(spot, strike, years, rate, vol,
                            dividend_yield, "call")["price"]
    put = price_and_greeks(spot, strike, years, rate, vol,
                           dividend_yield, "put")["price"]
    residual = call - put - (spot * math.exp(-dividend_yield * years)
                             - strike * math.exp(-rate * years))
    if not math.isfinite(residual):
        raise ValueError("parity residual is not finite")
    return residual


def implied_vol(market_price, spot, strike, years, rate,
                dividend_yield=0.0, kind="call") -> Dict:
    """Bisection implied vol; refuses prices outside no-arbitrage bounds."""
    _validate(spot, strike, years, rate, 0.0, dividend_yield, kind)
    if isinstance(market_price, bool) \
            or not isinstance(market_price, (int, float)) \
            or not _finite(market_price) or market_price < 0:
        raise ValueError("market_price must be finite and >= 0")
    if years == 0.0:
        raise ValueError("implied vol is undefined at expiry")
    lower = price_and_greeks(spot, strike, years, rate, 0.0,
                             dividend_yield, kind)["price"]
    upper = (spot * math.exp(-dividend_yield * years) if kind == "call"
             else strike * math.exp(-rate * years))
    # Tolerance scales with the contract: an absolute 1e-12 accepted a
    # price far below the lower bound (relatively) for tiny underlyings
    # and rejected float noise for huge ones.
    tol = 1e-12 * max(1.0, upper)
    if market_price < lower - tol or market_price > upper + tol:
        return {"pass": False, "reason": "price_outside_no_arbitrage_bounds",
                "lower_bound": lower, "upper_bound": upper,
                "live_execution": False, "live_trading_authorized": False}
    # A price inside the no-arbitrage bounds can still need vol above
    # the 5.0 search ceiling (e.g. near the upper bound at short
    # expiry). Bisection then saturates at ~5.0 and previously
    # reported pass with a vol that reprices far from the market
    # price -- refuse instead of masking the saturation.
    ceiling_price = price_and_greeks(spot, strike, years, rate, 5.0,
                                     dividend_yield, kind)["price"]
    if market_price > ceiling_price + tol:
        return {"pass": False,
                "reason": "implied_vol_above_search_ceiling",
                "lower_bound": lower, "upper_bound": upper,
                "price_at_vol_ceiling": ceiling_price,
                "vol_ceiling": 5.0,
                "live_execution": False, "live_trading_authorized": False}
    lo, hi = 0.0, 5.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        price = price_and_greeks(spot, strike, years, rate, mid,
                                 dividend_yield, kind)["price"]
        if price < market_price:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-12:
            break
    solved = 0.5 * (lo + hi)
    repriced = price_and_greeks(spot, strike, years, rate, solved,
                                dividend_yield, kind)["price"]
    if abs(repriced - market_price) > 1e-9 * max(1.0, upper):
        return {"pass": False, "reason": "implied_vol_did_not_reprice",
                "lower_bound": lower, "upper_bound": upper,
                "repriced_at_solved_vol": repriced,
                "live_execution": False, "live_trading_authorized": False}
    return {"pass": True, "implied_vol": solved,
            "lower_bound": lower, "upper_bound": upper,
            "live_execution": False, "live_trading_authorized": False}
