"""#382/#388 historical VaR/ES + scenario stress (complements historical_var_es)."""
import math
from typing import List, Dict
def historical_var(returns: List[float], confidence: float = 0.95) -> float:
    if not returns or not (0 < confidence < 1): raise ValueError("returns + confidence in (0,1)")
    if any(not math.isfinite(float(x)) for x in returns): raise ValueError("returns must be finite")
    r = sorted(returns); idx = int(math.floor((1 - confidence) * (len(r) - 1)))
    return -r[idx]
def historical_es(returns: List[float], confidence: float = 0.95) -> float:
    if not returns or not (0 < confidence < 1): raise ValueError("returns + confidence in (0,1)")
    if any(not math.isfinite(float(x)) for x in returns): raise ValueError("returns must be finite")
    r = sorted(returns); k = max(1, int(math.ceil((1 - confidence) * len(r))))
    return -sum(r[:k]) / k
def stress(positions: Dict[str, float], shocks: Dict[str, float],
           loss_limit: float = None) -> Dict:
    if not isinstance(positions, dict) or not positions:
        raise ValueError("positions required")
    if not isinstance(shocks, dict) or not shocks:
        raise ValueError("shocks required")
    for name, values in (("positions", positions), ("shocks", shocks)):
        if any(isinstance(v, bool) or not math.isfinite(float(v)) for v in values.values()):
            raise ValueError(f"{name} values must be finite")
    if any(float(sh) < -1.0 for sh in shocks.values()):
        raise ValueError("shocks must be >= -1.0 (-100%)")
    if loss_limit is not None and (not math.isfinite(float(loss_limit)) or loss_limit < 0):
        raise ValueError("loss_limit must be finite and non-negative")
    pnl = sum(float(positions.get(s, 0.0)) * float(sh) for s, sh in shocks.items())
    return {"scenario_pnl": pnl,
            "breach": bool(loss_limit is not None and pnl < -loss_limit),
            "loss_limit": loss_limit,
            "live_execution": False, "research_primitive": True,
            "live_trading_authorized": False}
