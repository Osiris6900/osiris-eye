"""#391 confidence-weighted signal vote (complements signal_conflict_resolver)."""
from typing import List, Dict
def resolve(signals: List[Dict], abstain_below: float = 0.0) -> Dict:
    if not signals: raise ValueError("signals required")
    score = sum(s["direction"] * s.get("confidence", 1.0) for s in signals)
    total = sum(s.get("confidence", 1.0) for s in signals) or 1.0
    net = score / total
    action = "abstain" if abs(net) <= abstain_below else ("buy" if net > 0 else "sell")
    return {"net": net, "action": action, "count": len(signals), "research_primitive": True}
