"""#391 confidence-weighted signal vote (complements signal_conflict_resolver)."""
import math
from typing import List, Dict


def resolve(signals: List[Dict], abstain_below: float = 0.0) -> Dict:
    if not isinstance(signals, (list, tuple)) or not signals:
        raise ValueError("signals required")
    if not math.isfinite(abstain_below) or not 0 <= abstain_below <= 1:
        raise ValueError("abstain_below must be in [0, 1]")
    score = total = 0.0
    for signal in signals:
        if not isinstance(signal, dict) or "direction" not in signal:
            raise ValueError("each signal needs a direction")
        direction, confidence = signal["direction"], signal.get("confidence", 1.0)
        if isinstance(direction, bool) or direction not in (-1, 0, 1):
            raise ValueError("direction must be -1, 0 or 1")
        if isinstance(confidence, bool) or not math.isfinite(float(confidence)) \
                or not 0 <= float(confidence) <= 1:
            raise ValueError("confidence must be finite and in [0, 1]")
        score += direction * float(confidence)
        total += float(confidence)
    net = score / total if total > 0 else 0.0
    action = "abstain" if abs(net) <= abstain_below else ("buy" if net > 0 else "sell")
    return {"net": net, "action": action, "count": len(signals),
            "research_primitive": True, "live_trading_authorized": False}
