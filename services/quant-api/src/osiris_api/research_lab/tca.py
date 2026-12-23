"""#389 square-root impact TCA (complements analyze_execution_quality).

Research heuristic only: uncalibrated, paper-only, never live authorization.
Strict numeric types (bool/str rejected); missing/invalid inputs fail closed.
"""
from typing import Dict
import math


def _finite(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except OverflowError:  # huge int is invalid input, never a crash
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def square_root_impact(qty: float, adv: float, sigma: float, k: float = 0.5) -> float:
    qty, adv, sigma, k = (_finite("qty", qty), _finite("adv", adv),
                          _finite("sigma", sigma), _finite("k", k))
    if qty <= 0:
        raise ValueError("qty must be positive")
    if adv <= 0:
        raise ValueError("adv must be > 0")
    if sigma < 0 or k < 0:
        raise ValueError("sigma and k must be non-negative")
    result = k * sigma * math.sqrt(qty / adv)
    if not math.isfinite(result):
        raise ValueError("impact result is not finite")
    return result


def estimate(qty: float, adv: float, sigma: float, price: float,
             commission_bps: float = 1.0, spread_bps: float = 2.0,
             k: float = 0.5) -> Dict:
    qty = _finite("qty", qty)
    adv = _finite("adv", adv)
    price = _finite("price", price)
    commission_bps = _finite("commission_bps", commission_bps)
    spread_bps = _finite("spread_bps", spread_bps)
    if price <= 0:
        raise ValueError("price must be positive")
    if commission_bps < 0 or spread_bps < 0:
        raise ValueError("cost bps must be non-negative")
    impact = square_root_impact(qty, adv, sigma, k)
    half_spread_bps = spread_bps / 2
    total_bps = impact * 1e4 + half_spread_bps + commission_bps
    notional = price * qty
    participation = qty / adv
    computed = (impact * 1e4, total_bps, notional, participation,
                total_bps / 1e4 * notional, impact * notional,
                half_spread_bps / 1e4 * notional,
                commission_bps / 1e4 * notional)
    if not all(math.isfinite(v) for v in computed):
        # Finite inputs can overflow to inf/nan; an infinite cost estimate
        # is not a publishable TCA number (fail closed, like prod TCA).
        raise ValueError("tca estimate result is not finite")
    return {"estimated_cost": total_bps / 1e4 * notional,
            "impact_bps": impact * 1e4,
            "half_spread_bps": half_spread_bps,
            "commission_bps": commission_bps,
            "impact_k": _finite("k", k),
            "total_cost_bps": total_bps,
            "estimated_impact_cost": impact * notional,
            "estimated_spread_cost": half_spread_bps / 1e4 * notional,
            "estimated_commission_cost": commission_bps / 1e4 * notional,
            "participation": participation,
            # >100% of ADV: heuristic extrapolated far outside any plausible
            # calibration range; flag it instead of presenting a clean number.
            "participation_exceeds_adv": participation > 1,
            "model_validity": ("extrapolated_participation_above_adv"
                               if participation > 1 else "research_heuristic"),
            "calibrated": False,
            "research_primitive": True,
            "live_trading_authorized": False}
