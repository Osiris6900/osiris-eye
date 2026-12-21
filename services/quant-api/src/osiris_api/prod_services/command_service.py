"""#399 Command centre health aggregation (read-only, paper-only)."""
import time
from typing import Dict, List

_HEALTHY = ("ok", "healthy", "foundation", "primitive")


def aggregate_health(services: List[Dict]) -> Dict:
    if not isinstance(services, (list, tuple)) or not services:
        raise ValueError("services required (empty health view fails closed)")
    healthy_names, degraded_names = [], []
    for index, service in enumerate(services):
        if not isinstance(service, dict) or not isinstance(service.get("status"), str):
            raise ValueError("each service needs a status string")
        name = str(service.get("name") or f"service-{index}")
        if service["status"].lower() in _HEALTHY:
            healthy_names.append(name)
        else:
            degraded_names.append(name)
    overall = ("healthy" if not degraded_names
               else "down" if not healthy_names else "degraded")
    return {"total": len(services), "healthy": len(healthy_names),
            "degraded": len(degraded_names),
            "healthy_services": sorted(healthy_names),
            "degraded_services": sorted(degraded_names),
            "overall_status": overall,
            "live_trading_authorized": False, "timestamp": time.time()}
