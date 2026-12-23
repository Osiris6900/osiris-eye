"""#391 confidence-weighted signal vote (complements signal_conflict_resolver).

Fail-closed: confidence is required (a missing confidence never defaults to
maximum), booleans/strings are not numbers, unknown fields are refused, and
the book is bounded. This primitive has no priority, risk-override,
idempotency, or audit semantics; use ``signal_conflict_resolver`` for those.
"""
import math
from typing import List, Dict

MAX_SIGNALS = 100


def _unit_interval(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be in [0, 1]")
    try:
        number = float(value)
    except OverflowError:  # huge int is invalid input, never a crash
        raise ValueError(f"{name} must be in [0, 1]") from None
    if not math.isfinite(number) or not 0 <= number <= 1:
        raise ValueError(f"{name} must be in [0, 1]")
    return number


def resolve(signals: List[Dict], abstain_below: float = 0.0) -> Dict:
    if not isinstance(signals, (list, tuple)) or not 1 <= len(signals) <= MAX_SIGNALS:
        raise ValueError("signals required")
    threshold = _unit_interval(abstain_below, "abstain_below")
    terms, weights = [], []
    for signal in signals:
        if not isinstance(signal, dict) or set(signal) != {"direction", "confidence"}:
            raise ValueError("each signal needs exactly direction and confidence")
        direction = signal["direction"]
        if isinstance(direction, bool) or not isinstance(direction, int) or direction not in (-1, 0, 1):
            raise ValueError("direction must be -1, 0 or 1")
        confidence = _unit_interval(signal["confidence"], "confidence")
        terms.append(direction * confidence)
        weights.append(confidence)
    score, total = math.fsum(terms), math.fsum(weights)
    net = score / total if total > 0 else 0.0
    action = "abstain" if abs(net) <= threshold else ("buy" if net > 0 else "sell")
    return {"net": net, "action": action, "count": len(signals),
            "research_primitive": True, "live_trading_authorized": False}
