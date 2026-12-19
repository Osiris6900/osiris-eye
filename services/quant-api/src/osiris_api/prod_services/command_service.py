"""#399 Production command centre with live health aggregation."""
from typing import Dict, List
def aggregate_health(services: List[Dict]) -> Dict:
    total = len(services)
    healthy = sum(1 for s in services if s.get("status") == "ok")
    degraded = total - healthy
    return {"total": total, "healthy": healthy, "degraded": degraded,
            "live_trading_authorized": False, "timestamp": __import__("time").time()}
