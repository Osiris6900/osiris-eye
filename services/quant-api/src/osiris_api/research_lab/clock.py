"""#378 Time sync + event ordering — fail-closed on drift."""
from typing import Dict
def evaluate(offset_ms: float, max_offset_ms: float = 250.0) -> Dict:
    healthy = abs(offset_ms) <= max_offset_ms
    return {"status": "healthy" if healthy else "degraded",
            "offset_ms": offset_ms, "orders_fail_closed": not healthy,
            "live_trading_authorized": False}
def ordered(events) -> bool:
    ts = [e.get("event_time", "") for e in events]
    return all(a <= b for a, b in zip(ts, ts[1:]))
