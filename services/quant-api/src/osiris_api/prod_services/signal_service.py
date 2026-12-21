"""#391 Signal conflict resolution: confidence-weighted vote, paper-only.

The result is an advisory decision only: ``routed`` is False and
``live_trading_authorized`` is False (previously ``routed=True`` contradicted
the paper-only invariant). Invalid directions/confidences fail closed.
"""
import math


def route_signals(signals: list, strategy_id: str,
                  abstain_below: float = 0.1) -> dict:
    if not isinstance(strategy_id, str) or not strategy_id.strip():
        raise ValueError("strategy_id required")
    if not math.isfinite(abstain_below) or not 0 <= abstain_below <= 1:
        raise ValueError("abstain_below must be in [0, 1]")
    if not isinstance(signals, (list, tuple)) or not signals:
        raise ValueError("signals required")
    score = total = 0.0
    for signal in signals:
        if not isinstance(signal, dict) or "direction" not in signal:
            raise ValueError("each signal needs a direction")
        direction = signal["direction"]
        confidence = signal.get("confidence", 1.0)
        if isinstance(direction, bool) or direction not in (-1, 0, 1):
            raise ValueError("direction must be -1, 0 or 1")
        if isinstance(confidence, bool) or not math.isfinite(float(confidence)) \
                or not 0 <= float(confidence) <= 1:
            raise ValueError("confidence must be finite and in [0, 1]")
        score += direction * float(confidence)
        total += float(confidence)
    if total <= 0:
        return {"strategy": strategy_id, "net": 0.0, "action": "abstain",
                "count": len(signals), "live_execution": False,
                "live_trading_authorized": False, "routed": False}
    net = score / total
    action = "abstain" if abs(net) <= abstain_below else ("buy" if net > 0 else "sell")
    return {"strategy": strategy_id, "net": net, "action": action,
            "count": len(signals), "live_execution": False,
            "live_trading_authorized": False, "routed": False}
