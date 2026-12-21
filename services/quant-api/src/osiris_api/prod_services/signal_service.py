"""#391 Signal conflict resolution: confidence-weighted vote, paper-only.

The result is an advisory decision only: ``routed`` is False and
``live_trading_authorized`` is False (previously ``routed=True`` contradicted
the paper-only invariant). Invalid directions/confidences fail closed:
confidence is required (never defaults to maximum), booleans/strings are
not numbers, unknown fields are refused, and the book is bounded. This
primitive has no priority, risk-override, idempotency, or audit semantics;
use ``signal_conflict_resolver`` for those.
"""
import math

MAX_SIGNALS = 100


def _unit_interval(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be in [0, 1]")
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 1:
        raise ValueError(f"{name} must be in [0, 1]")
    return number


def route_signals(signals: list, strategy_id: str,
                  abstain_below: float = 0.1) -> dict:
    if (not isinstance(strategy_id, str) or not strategy_id.strip()
            or len(strategy_id) > 128
            or any(ord(char) < 32 or ord(char) == 127 for char in strategy_id)):
        raise ValueError("strategy_id required")
    threshold = _unit_interval(abstain_below, "abstain_below")
    if not isinstance(signals, (list, tuple)) or not 1 <= len(signals) <= MAX_SIGNALS:
        raise ValueError("signals required")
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
    if total <= 0:
        return {"strategy": strategy_id, "net": 0.0, "action": "abstain",
                "count": len(signals), "live_execution": False,
                "live_trading_authorized": False, "routed": False}
    net = score / total
    action = "abstain" if abs(net) <= threshold else ("buy" if net > 0 else "sell")
    return {"strategy": strategy_id, "net": net, "action": action,
            "count": len(signals), "live_execution": False,
            "live_trading_authorized": False, "routed": False}
