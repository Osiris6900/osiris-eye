"""System 25 (Options & Derivatives Intelligence) deepening.

Chain-level diagnostics over a caller-supplied options chain, building
on the Black-Scholes primitives in ``research_lab.derivatives``:

* gamma exposure (GEX) and delta/vega exposure aggregated from open
  interest, under an explicitly assumed dealer sign convention
  (calls positive, puts negative) -- dealer positioning is *not*
  observed, so the sign is a labelled assumption, never a fact;
* max pain per expiry (the settlement price minimising aggregate
  intrinsic payout to option holders);
* at-the-money implied vol per expiry, IV term-structure slope, and
  IV skew as the regression slope of implied vol on log-moneyness;
* put/call ratios (volume and open interest), open-interest
  concentration (top-strike share, Herfindahl index), and optional
  IV rank/percentile against a caller-supplied IV history.

Honest limits: there is no options-chain feed behind this module, the
sample is whatever the caller supplied, thresholds are uncalibrated
heuristics, and none of this is a validated edge or a trade signal.
Paper/research only; ``live_trading_authorized`` is always False.
"""
from __future__ import annotations

import math
from typing import Any

from .research_lab.derivatives import price_and_greeks

SYSTEM_ID = 25
MAX_CONTRACTS = 5_000
_CONTRACT_MULTIPLIER = 100.0
_FIELDS = {"strike", "kind", "expiry_days", "implied_vol",
           "open_interest", "volume"}


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        out = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(out):
        raise ValueError(f"{name} must be a finite number")
    return out


def _integer(value: Any, name: str, *, minimum: int,
             maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or not minimum <= value <= maximum:
        raise ValueError(
            f"{name} must be an integer in [{minimum}, {maximum}]")
    return value


def _contract(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != _FIELDS:
        raise ValueError(
            f"contracts[{index}] must have exactly {sorted(_FIELDS)}")
    strike = _finite(raw["strike"], f"contracts[{index}].strike")
    if not 0 < strike <= 1e12:
        raise ValueError(f"contracts[{index}].strike must be in (0, 1e12]")
    if raw["kind"] not in ("call", "put"):
        raise ValueError(f"contracts[{index}].kind must be call or put")
    iv = _finite(raw["implied_vol"], f"contracts[{index}].implied_vol")
    if not 0 < iv <= 5.0:
        raise ValueError(
            f"contracts[{index}].implied_vol must be in (0, 5]")
    return {
        "strike": strike,
        "kind": raw["kind"],
        "expiry_days": _integer(raw["expiry_days"],
                                f"contracts[{index}].expiry_days",
                                minimum=1, maximum=3650),
        "implied_vol": iv,
        "open_interest": _integer(raw["open_interest"],
                                  f"contracts[{index}].open_interest",
                                  minimum=0, maximum=10 ** 12),
        "volume": _integer(raw["volume"], f"contracts[{index}].volume",
                           minimum=0, maximum=10 ** 12),
    }


def _max_pain(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Settlement strike minimising holder intrinsic payout (ties: low)."""
    candidates = sorted({r["strike"] for r in rows})
    best_strike, best_payout = candidates[0], None
    for settle in candidates:
        payout = _CONTRACT_MULTIPLIER * sum(
            r["open_interest"] * (
                max(settle - r["strike"], 0.0) if r["kind"] == "call"
                else max(r["strike"] - settle, 0.0))
            for r in rows)
        if best_payout is None or payout < best_payout:
            best_strike, best_payout = settle, payout
    return {"max_pain_strike": best_strike,
            "holder_payout_at_max_pain": best_payout}


def _skew_slope(rows: list[dict[str, Any]], spot: float) -> float | None:
    """OLS slope of implied vol on log-moneyness; None if unidentified."""
    points = [(math.log(r["strike"] / spot), r["implied_vol"])
              for r in rows]
    if len({x for x, _ in points}) < 3:
        return None
    mean_x = sum(x for x, _ in points) / len(points)
    mean_y = sum(y for _, y in points) / len(points)
    denom = sum((x - mean_x) ** 2 for x, _ in points)
    if denom == 0.0:
        return None
    return sum((x - mean_x) * (y - mean_y) for x, y in points) / denom


def evaluate_options_chain(contracts: Any, *, spot: Any, rate: Any = 0.0,
                           dividend_yield: Any = 0.0,
                           iv_history: Any = None) -> dict[str, Any]:
    """Evaluate a caller-supplied chain. Raises ValueError if malformed."""
    spot = _finite(spot, "spot")
    if not 0 < spot <= 1e12:
        raise ValueError("spot must be in (0, 1e12]")
    rate = _finite(rate, "rate")
    dividend_yield = _finite(dividend_yield, "dividend_yield")
    if not -1.0 <= rate <= 1.0 or not -1.0 <= dividend_yield <= 1.0:
        raise ValueError("rate and dividend_yield must be in [-1, 1]")
    if not isinstance(contracts, (list, tuple)) \
            or not 1 <= len(contracts) <= MAX_CONTRACTS:
        raise ValueError(f"contracts must be a list of 1..{MAX_CONTRACTS}")
    rows = [_contract(raw, i) for i, raw in enumerate(contracts)]
    keys = [(r["strike"], r["kind"], r["expiry_days"]) for r in rows]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate (strike, kind, expiry_days) contract")

    history: list[float] | None = None
    if iv_history is not None:
        if not isinstance(iv_history, (list, tuple)) \
                or not 2 <= len(iv_history) <= 10_000:
            raise ValueError("iv_history must be a list of 2..10000 values")
        history = [_finite(v, f"iv_history[{i}]")
                   for i, v in enumerate(iv_history)]
        if any(not 0 < v <= 5.0 for v in history):
            raise ValueError("iv_history values must be in (0, 5]")

    call_gex = put_gex = delta_exposure = vega_exposure = 0.0
    for row in rows:
        greeks = price_and_greeks(
            spot, row["strike"], row["expiry_days"] / 365.0, rate,
            row["implied_vol"], dividend_yield, row["kind"])
        # GEX per 1% underlying move under the assumed convention.
        gex = (greeks["gamma"] * row["open_interest"]
               * _CONTRACT_MULTIPLIER * spot * spot * 0.01)
        if row["kind"] == "call":
            call_gex += gex
        else:
            put_gex -= gex
        delta_exposure += (greeks["delta"] * row["open_interest"]
                           * _CONTRACT_MULTIPLIER * spot)
        vega_exposure += (greeks["vega"] * row["open_interest"]
                          * _CONTRACT_MULTIPLIER)
    aggregates = (call_gex, put_gex, delta_exposure, vega_exposure)
    if not all(math.isfinite(v) for v in aggregates):
        raise ValueError("exposure aggregates overflow")

    expiries = sorted({r["expiry_days"] for r in rows})
    per_expiry = []
    for days in expiries:
        group = [r for r in rows if r["expiry_days"] == days]
        atm_strike = min({r["strike"] for r in group},
                         key=lambda k: (abs(math.log(k / spot)), k))
        atm_ivs = [r["implied_vol"] for r in group
                   if r["strike"] == atm_strike]
        per_expiry.append({
            "expiry_days": days,
            "contracts": len(group),
            "atm_strike": atm_strike,
            "atm_implied_vol": sum(atm_ivs) / len(atm_ivs),
            "iv_skew_slope": _skew_slope(group, spot),
            **_max_pain(group),
        })

    if len(per_expiry) >= 2:
        first, last = per_expiry[0], per_expiry[-1]
        term_slope = ((last["atm_implied_vol"] - first["atm_implied_vol"])
                      / ((last["expiry_days"] - first["expiry_days"])
                         / 365.0))
        term_inverted = last["atm_implied_vol"] < first["atm_implied_vol"]
    else:
        term_slope, term_inverted = None, None

    call_volume = sum(r["volume"] for r in rows if r["kind"] == "call")
    put_volume = sum(r["volume"] for r in rows if r["kind"] == "put")
    call_oi = sum(r["open_interest"] for r in rows if r["kind"] == "call")
    put_oi = sum(r["open_interest"] for r in rows if r["kind"] == "put")
    oi_by_strike: dict[float, int] = {}
    for row in rows:
        oi_by_strike[row["strike"]] = (oi_by_strike.get(row["strike"], 0)
                                       + row["open_interest"])
    total_oi = call_oi + put_oi
    if total_oi:
        shares = [oi / total_oi for oi in oi_by_strike.values()]
        top_share, hhi = max(shares), sum(s * s for s in shares)
    else:
        top_share = hhi = None

    current_iv = per_expiry[0]["atm_implied_vol"]
    iv_rank = iv_percentile = None
    if history is not None:
        lo, hi = min(history), max(history)
        iv_rank = (current_iv - lo) / (hi - lo) if hi > lo else None
        iv_percentile = (sum(1 for v in history if v <= current_iv)
                         / len(history))

    strikes = {r["strike"] for r in rows}
    verdict = ("insufficient_chain"
               if len(rows) < 6 or len(strikes) < 3
               else "diagnostics_computed")
    return {
        "system": SYSTEM_ID,
        "primitive": "options_chain_intelligence",
        "contracts": len(rows),
        "strikes": len(strikes),
        "expiries_days": expiries,
        "spot": spot,
        "call_gex_per_1pct": call_gex,
        "put_gex_per_1pct": put_gex,
        "net_gex_per_1pct": call_gex + put_gex,
        "gex_sign_convention": "assumed_dealer_long_calls_short_puts",
        "dealer_positioning_observed": False,
        "net_delta_exposure": delta_exposure,
        "vega_exposure_per_vol_point": vega_exposure / 100.0,
        "put_call_volume_ratio": (put_volume / call_volume
                                  if call_volume else None),
        "put_call_open_interest_ratio": (put_oi / call_oi
                                         if call_oi else None),
        "total_open_interest": total_oi,
        "top_strike_oi_share": top_share,
        "oi_herfindahl": hhi,
        "per_expiry": per_expiry,
        "nearest_max_pain_strike": per_expiry[0]["max_pain_strike"],
        "iv_term_structure_slope_per_year": term_slope,
        "iv_term_structure_inverted": term_inverted,
        "current_atm_implied_vol": current_iv,
        "iv_rank": iv_rank,
        "iv_percentile": iv_percentile,
        "verdict": verdict,
        "thresholds_calibrated": False,
        "options_chain_feed_connected": False,
        "validated_edge": False,
        "paper_only": True,
        "live_execution": False,
        "live_trading_authorized": False,
    }
