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
    # "api"/" API " are one module: as two rows a duplicated healthy
    # entry inflated the healthy count and could mask the real module.
    normalized: Dict[str, str] = {}
    for key, value in modules.items():
        if not isinstance(key, str):
            raise ValueError("module names must be non-empty strings")
        name = key.strip()
        if name.casefold() in normalized:
            raise ValueError("duplicate module name")
        normalized[name.casefold()] = name
    # No strip-laundering: "api\n"/"ok\n" are malformed labels, not the
    # healthy module/status with decoration.
    if any(not isinstance(k, str) or not k or k != k.strip()
           or len(k) > _MAX_LABEL
           or any(ord(c) < 32 or ord(c) == 127 for c in k)
           for k in modules):
        raise ValueError("module names must be non-empty strings")
    if any(not isinstance(v, str) or not v or v != v.strip()
           or len(v) > _MAX_LABEL
           or any(ord(c) < 32 or ord(c) == 127 for c in v)
           for v in modules.values()):
        raise ValueError("module statuses must be strings")
    total = len(modules)
    healthy_names = sorted(k for k, v in modules.items()
                           if v.lower() in _HEALTHY)
    degraded_names = sorted(k for k in modules
                            if k not in healthy_names)
    overall = ("healthy" if not degraded_names
               else "down" if not healthy_names else "degraded")
    return {"total": total, "healthy": len(healthy_names),
            "degraded": len(degraded_names),
            "healthy_modules": healthy_names, "degraded_modules": degraded_names,
            "overall_status": overall,
            "live_trading_authorized": False, "research_primitive": True}
