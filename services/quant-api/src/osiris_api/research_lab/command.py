"""#399 operator health snapshot (read-only, no live path)."""
from typing import Dict
def snapshot(modules: Dict[str, str]) -> Dict:
    total = len(modules)
    ok = sum(1 for v in modules.values() if v in ("ok","foundation","primitive","healthy"))
    return {"total": total, "healthy": ok, "degraded": total-ok,
            "live_trading_authorized": False, "research_primitive": True}
