"""#399 operator health snapshot (read-only, no live path)."""
from typing import Dict

_HEALTHY = ("ok", "healthy")
MAX_MODULES = 10_000
_MAX_LABEL = 256


def snapshot(modules: Dict[str, str]) -> Dict:
    if not isinstance(modules, dict) or not modules:
        raise ValueError("modules required (empty snapshot fails closed)")
    if len(modules) > MAX_MODULES:
        raise ValueError(f"modules exceeds {MAX_MODULES} entries")
    if any(not isinstance(k, str) or not k.strip()
           or len(k) > _MAX_LABEL for k in modules):
        raise ValueError("module names must be non-empty strings")
    if any(not isinstance(v, str) or not v.strip()
           or len(v) > _MAX_LABEL for v in modules.values()):
        raise ValueError("module statuses must be strings")
    # "api"/" API " are one module: as two rows a duplicated healthy
    # entry inflated the healthy count and could mask the real module.
    normalized: Dict[str, str] = {}
    for key, value in modules.items():
        name = key.strip()
        if name.casefold() in normalized:
            raise ValueError("duplicate module name")
        normalized[name.casefold()] = name
    total = len(modules)
    healthy_names = sorted(k.strip() for k, v in modules.items()
                           if v.strip().lower() in _HEALTHY)
    degraded_names = sorted(k.strip() for k in modules
                            if k.strip() not in healthy_names)
    overall = ("healthy" if not degraded_names
               else "down" if not healthy_names else "degraded")
    return {"total": total, "healthy": len(healthy_names),
            "degraded": len(degraded_names),
            "healthy_modules": healthy_names, "degraded_modules": degraded_names,
            "overall_status": overall,
            "live_trading_authorized": False, "research_primitive": True}
