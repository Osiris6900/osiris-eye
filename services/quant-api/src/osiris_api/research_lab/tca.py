"""#389 square-root impact TCA (complements analyze_execution_quality)."""
from typing import Dict
import math
from typing import Dict
def square_root_impact(qty: float, adv: float, sigma: float, k: float = 0.5) -> float:
    if adv <= 0: raise ValueError("adv must be > 0")
    return k * sigma * math.sqrt(max(qty, 0) / adv)
def estimate(qty: float, adv: float, sigma: float, price: float,
             commission_bps: float = 1.0, spread_bps: float = 2.0) -> Dict:
    impact = square_root_impact(qty, adv, sigma)
    cost = (impact + spread_bps/1e4/2 + commission_bps/1e4) * price * qty
    return {"estimated_cost": cost, "impact_bps": impact*1e4,
            "participation": qty/adv, "research_primitive": True}
