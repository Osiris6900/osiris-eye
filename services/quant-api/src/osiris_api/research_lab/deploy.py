"""#384 Deployment control centre — fail-closed release gate.

A release is allowed only with pinned actions, a real version change,
an available rollback and an armed kill switch. Production additionally
requires a signed release and a passed canary; staging must not target
the production environment. This gate decides only — it deploys nothing
and never authorizes live trading.
"""
from typing import Dict


def gate(current: str, target: str, *, pinned: bool,
         rollback_available: bool, signed_release=None,
         environment: str = "staging", target_environment=None,
         canary_passed=None, kill_switch_armed: bool = True) -> Dict:
    def deny(reason):
        return {"allow": False, "reason": reason, "from": current,
                "to": target, "rollback_available": rollback_available,
                "live_execution": False,
                "live_trading_authorized": False}

    if not isinstance(current, str) or not current.strip() \
            or not isinstance(target, str) or not target.strip():
        return deny("invalid_version")
    if environment not in ("staging", "production"):
        return deny("unknown_environment")
    if target_environment is not None \
            and target_environment != environment:
        return deny("environment_mismatch")
    if pinned is not True:
        return deny("unpinned_actions")
    if target == current:
        return deny("no_change")
    if rollback_available is not True:
        return deny("rollback_unavailable")
    if kill_switch_armed is not True:
        return deny("kill_switch_not_armed")
    if signed_release is False:
        return deny("unsigned_release")
    if environment == "production":
        if signed_release is not True:
            return deny("signed_release_required")
        if canary_passed is not True:
            return deny("canary_not_passed")
    return {"allow": True, "reason": "ok", "from": current, "to": target,
            "environment": environment,
            "rollback_available": True, "live_execution": False,
            "live_trading_authorized": False}
