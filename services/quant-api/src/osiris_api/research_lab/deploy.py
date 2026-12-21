"""#384 Deployment control centre — version pin + rollback gate."""
from typing import Dict
def gate(current: str, target: str, *, pinned: bool, rollback_available: bool) -> Dict:
    if not pinned:
        return {"allow": False, "reason": "unpinned_actions"}
    if target == current:
        return {"allow": False, "reason": "no_change"}
    return {"allow": True, "from": current, "to": target,
            "rollback_available": rollback_available, "live_execution": False}
