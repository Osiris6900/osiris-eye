"""#384 Deployment control centre — fail-closed release gate.

A release is allowed only with pinned actions, a real version increase,
an available rollback and an explicitly armed kill switch. Production
additionally requires a signed release and a passed canary; the target
environment must match the stated environment. Nothing is assumed:
omitted environment/kill-switch state denies. This gate decides only —
it deploys nothing and never authorizes live trading.
"""
import re

_VERSION = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?")


def _parse_version(value):
    if not isinstance(value, str):
        return None
    match = _VERSION.fullmatch(value)
    if not match or len(value) > 32:
        # Unbounded digit strings crash int() (digit limit) instead of
        # denying; a release version is short by construction.
        return None
    return tuple(int(part or 0) for part in match.groups())


def gate(current: str, target: str, *, pinned: bool,
         rollback_available: bool, signed_release=None,
         environment: str | None = None, target_environment=None,
         canary_passed=None, kill_switch_armed: bool = False) -> dict:
    def deny(reason):
        return {"allow": False, "reason": reason, "from": current,
                "to": target, "rollback_available": rollback_available,
                "live_execution": False,
                "live_trading_authorized": False}

    current_v, target_v = _parse_version(current), _parse_version(target)
    if current_v is None or target_v is None:
        return deny("invalid_version")
    if environment not in ("staging", "production"):
        return deny("unknown_environment")
    if target_environment is not None \
            and target_environment != environment:
        return deny("environment_mismatch")
    if pinned is not True:
        return deny("unpinned_actions")
    if target_v == current_v:
        return deny("no_change")
    if target_v < current_v:
        # A downgrade is a rollback and must go through the rollback path,
        # not be dressed up as a fresh deployment.
        return deny("downgrade_requires_rollback")
    if rollback_available is not True:
        return deny("rollback_unavailable")
    if kill_switch_armed is not True:
        return deny("kill_switch_not_armed")
    if signed_release is not None and not isinstance(signed_release, bool):
        return deny("invalid_signed_release_state")
    if signed_release is False:
        return deny("unsigned_release")
    if canary_passed is not None and not isinstance(canary_passed, bool):
        return deny("invalid_canary_state")
    if canary_passed is False:
        return deny("canary_failed")
    if environment == "production":
        if signed_release is not True:
            return deny("signed_release_required")
        if canary_passed is not True:
            return deny("canary_not_passed")
    return {"allow": True, "reason": "ok", "from": current, "to": target,
            "environment": environment,
            "rollback_available": True, "live_execution": False,
            "live_trading_authorized": False}
