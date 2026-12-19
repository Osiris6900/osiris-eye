"""#391 Production signal routing with conflict resolution."""
def route_signals(signals: list, strategy_id: str) -> dict:
    score = sum(s["direction"]*s.get("confidence",1) for s in signals)
    total = sum(s.get("confidence",1) for s in signals) or 1
    net = score/total
    action = "abstain" if abs(net) < 0.1 else ("buy" if net > 0 else "sell")
    return {"strategy": strategy_id, "net": net, "action": action,
            "live_execution": False, "routed": True}
