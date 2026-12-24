"""#373 Identity & access management — deny-by-default, fail-closed.

Pure decision helpers only: no session is minted here and no live path
exists. ``can`` requires an exact grant match; a bare string is never a
grant collection (``"adm" in "admin"`` must not grant anything).
"""
import math
from typing import Dict

# Role -> permitted actions. Anything not listed is denied, including
# unknown roles and unknown actions. Auditor/analyst are read-oriented;
# only trader may submit *paper* orders; nobody may trade live.
ROLE_ACTIONS = {
    "admin": frozenset({"manage_users", "manage_config", "view_audit",
                        "view_positions", "view_market_data"}),
    "trader": frozenset({"submit_paper_order", "cancel_paper_order",
                         "view_positions", "view_market_data"}),
    "analyst": frozenset({"run_backtest", "view_positions",
                          "view_market_data"}),
    "auditor": frozenset({"view_audit", "view_positions",
                          "view_market_data"}),
}
# Roles that must present MFA before a session is considered valid.
MFA_REQUIRED_ROLES = frozenset({"admin", "trader"})


def can(grants, required: str) -> Dict:
    """Exact-match grant check. Malformed input denies, never raises."""
    if not isinstance(required, str) or not required.strip() \
            or required != required.strip() or len(required) > 128 \
            or any(ord(c) < 32 or ord(c) == 127 for c in required):
        return {"granted": False, "role": required, "fail_closed": True,
                "reason": "invalid_required_role", "live_execution": False}
    if isinstance(grants, (str, bytes)) or not isinstance(
            grants, (list, tuple, set, frozenset)):
        return {"granted": False, "role": required, "fail_closed": True,
                "reason": "invalid_grants", "live_execution": False}
    if len(grants) > 10_000:
        return {"granted": False, "role": required, "fail_closed": True,
                "reason": "too_many_grants", "live_execution": False}
    allowed = any(isinstance(g, str) and g == required for g in grants)
    return {"granted": allowed, "role": required,
            "fail_closed": not allowed,
            "reason": "granted" if allowed else "role_not_granted",
            "live_execution": False}


def authorize(role: str, action: str) -> Dict:
    """Server-side RBAC decision for the four platform roles."""
    actions = ROLE_ACTIONS.get(role) if isinstance(role, str) else None
    if actions is None:
        return {"allowed": False, "role": role, "action": action,
                "reason": "unknown_role", "fail_closed": True,
                "live_execution": False, "live_trading_authorized": False}
    allowed = isinstance(action, str) and action in actions
    return {"allowed": allowed, "role": role, "action": action,
            "reason": "granted" if allowed else "action_not_permitted",
            "fail_closed": not allowed, "live_execution": False,
            "live_trading_authorized": False}


def session_valid(role: str, *, issued_at: float, now: float,
                  max_age_seconds: float = 3600.0,
                  mfa_verified: bool = False) -> dict:
    """Deterministic session gate: known role, fresh, MFA where required."""
    def deny(reason):
        return {"valid": False, "role": role, "reason": reason,
                "fail_closed": True, "live_execution": False,
                "live_trading_authorized": False}

    if not isinstance(role, str) or role not in ROLE_ACTIONS:
        return deny("unknown_role")
    for value in (issued_at, now, max_age_seconds):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return deny("invalid_timestamp")
        try:
            finite = math.isfinite(value)
        except OverflowError:  # huge int is invalid, never a crash
            finite = False
        if not finite:
            return deny("invalid_timestamp")
    if issued_at < 0 or now < 0 or issued_at > 4_102_444_800 \
            or now > 4_102_444_800:
        # Beyond 2100-01-01 epoch seconds is a forged/broken clock, not a
        # fresh session (issued_at == now == 1e15 used to validate).
        # A pre-epoch "session" is a broken/forged clock reading, not a
        # fresh session that happens to satisfy the age arithmetic.
        return deny("invalid_timestamp")
    if max_age_seconds <= 0 or max_age_seconds > 3600:
        return deny("invalid_max_age")
    if now < issued_at:
        return deny("session_from_future")
    if now - issued_at > max_age_seconds:
        return deny("session_expired")
    if role in MFA_REQUIRED_ROLES and mfa_verified is not True:
        return deny("mfa_required")
    return {"valid": True, "role": role, "reason": "ok",
            "fail_closed": False, "live_execution": False,
            "live_trading_authorized": False}


def authorize_session(role: str, action: str, *, issued_at: float,
                      now: float, max_age_seconds: float = 3600.0,
                      mfa_verified: bool = False) -> Dict:
    """RBAC + session gate as one decision (#373).

    ``authorize`` alone checks only the role/action matrix and
    ``session_valid`` alone checks only freshness/MFA; a caller that wires
    just one of them silently drops the other half. This combined gate is
    the one route handlers should call: deny-by-default on unknown
    role/action, expired/future session, and missing MFA where required.
    """
    session = session_valid(role, issued_at=issued_at, now=now,
                            max_age_seconds=max_age_seconds,
                            mfa_verified=mfa_verified)
    if not session["valid"]:
        return {"allowed": False, "role": role, "action": action,
                "reason": session["reason"], "fail_closed": True,
                "live_execution": False, "live_trading_authorized": False}
    return authorize(role, action)
