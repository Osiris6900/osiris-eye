"""#389 Transaction-cost analysis: square-root impact estimate, paper-only."""
import math


def tca_calibrated(qty: float, adv: float, sigma: float, k: float = 0.5) -> dict:
    for name, value in (("qty", qty), ("adv", adv), ("sigma", sigma), ("k", k)):
        if isinstance(value, bool) or not math.isfinite(float(value)):
            raise ValueError(f"{name} must be finite")
    if qty <= 0:
        raise ValueError("qty must be positive")
    if adv <= 0:
        raise ValueError("adv must be > 0")
    if sigma < 0 or k < 0:
        raise ValueError("sigma and k must be non-negative")
    impact = k * sigma * math.sqrt(qty / adv)
    return {"impact_bps": impact * 1e4, "participation": qty / adv,
            "calibrated": True, "live_trading_authorized": False}
