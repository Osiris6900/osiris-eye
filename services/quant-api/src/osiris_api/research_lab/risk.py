"""#382/#388 historical VaR/ES + scenario stress (complements historical_var_es)."""
import math
from typing import List, Dict
def historical_var(returns: List[float], confidence: float = 0.95) -> float:
    if not returns or not (0 < confidence < 1): raise ValueError("returns + confidence in (0,1)")
    r = sorted(returns); idx = int(math.floor((1 - confidence) * (len(r) - 1)))
    return -r[idx]
def historical_es(returns: List[float], confidence: float = 0.95) -> float:
    if not returns: raise ValueError("returns required")
    r = sorted(returns); k = max(1, int(math.ceil((1 - confidence) * len(r))))
    return -sum(r[:k]) / k
def stress(positions: Dict[str, float], shocks: Dict[str, float]) -> Dict:
    pnl = sum(positions.get(s, 0.0) * sh for s, sh in shocks.items())
    return {"scenario_pnl": pnl, "live_execution": False, "research_primitive": True}
