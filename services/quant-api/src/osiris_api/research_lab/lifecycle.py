"""#381 Strategy lifecycle — state machine, live always blocked.

Promotion path is draft -> backtest -> shadow -> paper; paper can roll
back to shadow/backtest or retire. Entering shadow requires a passed
backtest and a pinned version; entering paper additionally requires a
passed shadow run, risk approval and a named approver. Every decision
returns a deterministic audit entry (caller supplies any timestamp).
"""
from typing import Dict

_TRANS = {
    "draft": {"backtest", "retired"},
    "backtest": {"shadow", "retired"},
    "shadow": {"paper", "backtest", "retired"},
    "paper": {"shadow", "backtest", "retired"},
    "retired": set(),
}
STATES = frozenset(_TRANS)


def transition(state: str, target: str, *, backtest_passed: bool = False,
               risk_approved: bool = False, shadow_passed: bool = False,
               approved_by=None, version=None) -> Dict:
    if state not in _TRANS:
        raise ValueError("invalid_state")

    def result(allowed, reason):
        return {"allowed": allowed, "reason": reason,
                "state": target if allowed else state,
                "audit_entry": {
                    "from_state": state, "to_state": target,
                    "allowed": allowed, "reason": reason,
                    "version": version, "approved_by": approved_by,
                    "live_execution": False,
                    "live_trading_authorized": False},
                "live_execution": False,
                "live_trading_authorized": False}

    if target == "live":
        return result(False, "live_execution_disabled")
    if target not in _TRANS[state]:
        return result(False, "illegal_transition")
    if target in ("shadow", "paper") and state in ("backtest", "shadow"):
        # Promotion (not rollback from paper) needs its gates.
        if not isinstance(version, str) or not version.strip():
            return result(False, "version_required")
        if backtest_passed is not True:
            return result(False, "gate_not_passed")
    if target == "paper":
        if shadow_passed is not True or risk_approved is not True:
            return result(False, "gate_not_passed")
        if not isinstance(approved_by, str) or not approved_by.strip():
            return result(False, "approval_required")
    return result(True, "ok")
