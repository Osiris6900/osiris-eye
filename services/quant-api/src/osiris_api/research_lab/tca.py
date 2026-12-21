"""#389 square-root impact TCA (complements analyze_execution_quality)."""
from typing import Dict
import math


def _finite(name, value):
    if isinstance(value, bool) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be finite")
    return float(value)



def square_root_impact(qty: float, adv: float, sigma: float, k: float = 0.5) -> float:
    qty, adv, sigma, k = (_finite("qty", qty), _finite("adv", adv),
                          _finite("sigma", sigma), _finite("k", k))
    if qty <= 0:
        raise ValueError("qty must be positive")
    if adv <= 0:
        raise ValueError("adv must be > 0")
    if sigma < 0 or k < 0:
        raise ValueError("sigma and k must be non-negative")
    return k * sigma * math.sqrt(qty / adv)


def estimate(qty: float, adv: float, sigma: float, price: float,
             commission_bps: float = 1.0, spread_bps: float = 2.0) -> Dict:
    price = _finite("price", price)
    commission_bps = _finite("commission_bps", commission_bps)
    spread_bps = _finite("spread_bps", spread_bps)
    if price <= 0:
        raise ValueError("price must be positive")
    if commission_bps < 0 or spread_bps < 0:
        raise ValueError("cost bps must be non-negative")
    impact = square_root_impact(qty, adv, sigma)
    cost = (impact + spread_bps / 1e4 / 2 + commission_bps / 1e4) * price * qty
    return {"estimated_cost": cost, "impact_bps": impact * 1e4,
            "participation": qty / adv, "research_primitive": True,
            "live_trading_authorized": False}
