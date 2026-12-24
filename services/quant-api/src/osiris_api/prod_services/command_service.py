"""#399 Command centre health aggregation (read-only, paper-only)."""
import time
from typing import Dict, List

_HEALTHY = ("ok", "healthy")


def aggregate_health(services: List[Dict]) -> Dict:
    if not isinstance(services, (list, tuple)) or not services \
            or len(services) > 10_000:
        raise ValueError("services required (empty health view fails closed)")
    healthy_names, degraded_names = [], []
    seen_names = set()
    for index, service in enumerate(services):
        if not isinstance(service, dict) or not isinstance(service.get("status"), str):
            raise ValueError("each service needs a status string")
        raw_name = service.get("name")
        if raw_name is not None and (not isinstance(raw_name, str)
                                     or not raw_name.strip()):
            raise ValueError("service name must be a non-empty string")
        name = raw_name.strip() if raw_name else f"service-{index}"
        if len(name) > 256 or len(service["status"]) > 256:
            raise ValueError("service name/status too long")
        # "API"/"api" are one service; duplicates inflate health counts.
        if name.casefold() in seen_names:
            raise ValueError("duplicate service name")
        seen_names.add(name.casefold())
        if not service["status"].strip():
            raise ValueError("each service needs a status string")
        if service["status"].strip().lower() in _HEALTHY:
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
