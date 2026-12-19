"""#382 Capital allocation controls — risk-budget with caps, fail-closed."""
from typing import List, Dict
def risk_budget(strategies: List[Dict], total_budget: float, max_weight: float = 0.4) -> Dict:
    if total_budget <= 0: raise ValueError("total_budget must be positive")
    shares = [s.get("risk_share", 0.0) for s in strategies]
    if any(s < 0 for s in shares): raise ValueError("risk_share must be >= 0")
    if sum(shares) > 1.0 + 1e-9: raise ValueError("risk_shares exceed 1.0")
    weights = {s["id"]: min(s.get("risk_share", 0.0), max_weight) for s in strategies}
    norm = sum(weights.values()) or 1.0
    return {"allocations": {k: round(v / norm * total_budget, 2) for k, v in weights.items()},
            "capped": any(w >= max_weight for w in weights.values()),
            "live_execution": False, "research_primitive": True}
