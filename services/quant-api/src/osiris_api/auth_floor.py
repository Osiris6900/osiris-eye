"""Fail-closed authentication floor shared by token/session paths.

Rules enforced here (paper-only; nothing here authorizes live
trading):

- Tokenless operation only in an *explicit* development environment
  (``env_policy.is_development_env``); unset/unknown env is
  production-like and fails closed.
- Configured tokens must clear the strength floor
  (``env_policy.is_weak_token``: >= 16 chars, no placeholder, no
  repeated pattern, no whitespace/control characters).
- A token shared between surfaces (shared API token reused as an
  admin role token, or vice versa) is a misconfiguration, never a
  credential: role separation must not collapse into one secret.
- Session records verify fail-closed: known role, issued not in the
  future beyond skew, expiry after issue, lifetime within the cap,
  not expired, not revoked (per-session or per-actor revocation
  epoch). MFA itself lives in ``control_plane.identity``
  (TOTP + replay rejection + lockout); this module never mints
  sessions and never accepts a session on shape alone when a
  revocation/expiry check fails.
"""
from __future__ import annotations

import hmac
import json
import math
from typing import Any, Mapping

from .env_policy import is_development_env, is_weak_token

KNOWN_ROLES = frozenset(
    {"viewer", "analyst", "operator", "risk_officer", "security_admin"})
MAX_SESSION_LIFETIME_SECONDS = 8 * 60 * 60
MAX_FUTURE_SKEW_SECONDS = 300


def tokenless_allowed(env: Mapping[str, str] | None = None) -> bool:
    """True only for an explicitly development-like environment."""
    return is_development_env(env)


def configured_token_acceptable(token: Any) -> bool:
    return isinstance(token, str) and bool(token) and not is_weak_token(token)


def shared_token_misconfiguration(env: Mapping[str, str]) -> bool:
    """True when the shared API token is reused as an admin token.

    Checks both the current admin map and the rotation-overlap
    previous map: an outgoing admin credential equal to the shared
    token collapses role separation just as surely. Malformed
    admin-token JSON is not judged here (AdminAuth already fails
    closed on it); only an exact reuse is reported.
    """
    api_token = env.get("OSIRIS_API_TOKEN", "")
    if not isinstance(api_token, str) or not api_token:
        return False
    supplied = api_token.encode("utf-8")
    for name in ("OSIRIS_ADMIN_TOKENS", "OSIRIS_ADMIN_TOKENS_PREVIOUS"):
        raw = env.get(name, "")
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        if any(
            isinstance(token, str)
            and hmac.compare_digest(supplied, token.encode("utf-8"))
            for token in parsed.values()
        ):
            return True
    return False


def verify_session_record(
    record: Any,
    *,
    now: float,
    revoked_session_ids: frozenset[str] | set[str] = frozenset(),
    actor_revoked_before: float | None = None,
    max_lifetime_seconds: float = MAX_SESSION_LIFETIME_SECONDS,
) -> dict[str, Any]:
    """Verify a session record fail-closed; never raises on bad input."""
    def deny(reason: str) -> dict[str, Any]:
        return {"valid": False, "reason": reason,
                "live_trading_authorized": False}

    if not isinstance(record, Mapping):
        return deny("session_record_invalid")
    if (isinstance(now, bool) or not isinstance(now, (int, float))
            or not math.isfinite(now) or now < 0):
        return deny("session_clock_invalid")
    if (isinstance(max_lifetime_seconds, bool)
            or not isinstance(max_lifetime_seconds, (int, float))
            or not math.isfinite(max_lifetime_seconds)
            or not 0 < max_lifetime_seconds <= MAX_SESSION_LIFETIME_SECONDS):
        return deny("session_max_lifetime_invalid")
    session_id = record.get("session_id")
    actor = record.get("actor")
    role = record.get("role")
    issued_at = record.get("issued_at")
    expires_at = record.get("expires_at")
    if not isinstance(session_id, str) or not 16 <= len(session_id) <= 128:
        return deny("session_id_invalid")
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
        return deny("session_actor_invalid")
    if role not in KNOWN_ROLES:
        return deny("session_role_unknown")
    for value in (issued_at, expires_at):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            return deny("session_timestamp_invalid")
    if issued_at > now + MAX_FUTURE_SKEW_SECONDS:
        return deny("session_issued_in_future")
    if expires_at <= issued_at:
        return deny("session_expiry_not_after_issue")
    if expires_at - issued_at > max_lifetime_seconds:
        return deny("session_lifetime_exceeds_cap")
    if now >= expires_at:
        return deny("session_expired")
    if record.get("revoked") is not False:
        return deny("session_revoked")
    if session_id in revoked_session_ids:
        return deny("session_revoked")
    if actor_revoked_before is not None:
        if (isinstance(actor_revoked_before, bool)
                or not isinstance(actor_revoked_before, (int, float))
                or not math.isfinite(actor_revoked_before)):
            return deny("session_revocation_epoch_invalid")
        if issued_at <= actor_revoked_before:
            return deny("session_revoked")
    return {"valid": True, "reason": None, "actor": actor, "role": role,
            "live_trading_authorized": False}


# --- Token rotation overlap (#374) -------------------------------------
# Rotating OSIRIS_API_TOKEN used to invalidate every client instantly,
# which discourages rotation. An operator may configure the outgoing
# token as OSIRIS_API_TOKEN_PREVIOUS with a hard expiry epoch in
# OSIRIS_API_TOKEN_PREVIOUS_EXPIRES_AT; it is honoured only inside
# that window and only when it clears the same strength floor, differs
# from the current token, and is not shared with an admin role token.
# Any malformed/expired/weak previous-token configuration is ignored
# (fail closed): it never extends access and never blocks the current
# token. The overlap is capped so a forgotten previous token cannot
# become a permanent second credential.
MAX_ROTATION_OVERLAP_SECONDS = 7 * 24 * 60 * 60


def previous_token_acceptable(env: Mapping[str, str], *, now: float) -> str | None:
    """Return the previous token iff rotation overlap is valid now."""
    if isinstance(now, bool) or not isinstance(now, (int, float)) \
            or not math.isfinite(now) or now < 0:
        return None
    previous = env.get("OSIRIS_API_TOKEN_PREVIOUS", "")
    if not configured_token_acceptable(previous):
        return None
    current = env.get("OSIRIS_API_TOKEN", "")
    if isinstance(current, str) and current and hmac.compare_digest(
            previous.encode("utf-8"), current.encode("utf-8")):
        return None  # same secret twice is not a rotation
    raw_expiry = env.get("OSIRIS_API_TOKEN_PREVIOUS_EXPIRES_AT", "")
    if not isinstance(raw_expiry, str) or not raw_expiry.strip():
        return None  # no expiry configured: never honour indefinitely
    try:
        expires_at = float(raw_expiry.strip())
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(expires_at) or expires_at <= now:
        return None
    if expires_at - now > MAX_ROTATION_OVERLAP_SECONDS:
        return None  # overlap window implausibly long: misconfiguration
    probe = dict(env)
    probe["OSIRIS_API_TOKEN"] = previous
    if shared_token_misconfiguration(probe):
        return None
    return previous
