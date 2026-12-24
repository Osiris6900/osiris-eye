"""#381 Strategy lifecycle — state machine, live always blocked.

Promotion path is draft -> backtest -> shadow -> paper; paper can roll
back to shadow/backtest or retire. Entering shadow requires a passed
backtest and a pinned version; entering paper additionally requires a
passed shadow run, risk approval, a named approver, and (when the
requester is known) an approver distinct from the requester.

Versions must be pinned/reproducible: floating aliases (``latest``,
``main``, ``head`` ...) anywhere as a token -- ``refs/heads/main``,
``origin/main``, ``release/latest``, ``v1-latest`` -- branch-ref
segments (``heads``/``remotes``), wildcard tokens (``v1.x``, ``1.X``),
malformed separators (``v1/``, ``v1//v2``, trailing ``.``/``-``/``+``),
whitespace/control characters and over-long values are rejected, so a
promotion can never silently point at whatever a mutable ref resolves
to later. A plain label such as ``v1`` stays valid: the registry binds
it immutably to an artifact digest. Identifiers echoed into
the audit entry are validated the same way, so a crafted approver or
version cannot inject lines into audit logs or bloat them; invalid
values are recorded as ``None`` with the denial reason, never raw.

Every decision returns a deterministic audit entry. This module is a
stateless verdict primitive; ``strategy_registry`` binds it to an
immutable version registry and a hash-chained audit log.
"""
import re
from typing import Dict, Optional

_TRANS = {
    "draft": {"backtest", "retired"},
    "backtest": {"shadow", "retired"},
    "shadow": {"paper", "backtest", "retired"},
    "paper": {"shadow", "backtest", "retired"},
    "retired": set(),
}
STATES = frozenset(_TRANS)

_FLOATING_ALIASES = frozenset({
    "latest", "main", "master", "head", "develop", "dev", "current",
    "stable", "nightly", "edge", "canary", "prod", "production",
})
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-+/]{0,127}$")
_IDENT_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{1,128}$")


_MUTABLE_TOKENS = _FLOATING_ALIASES | {"heads", "remotes", "x"}
_TOKEN_SPLIT_RE = re.compile(r"[/._\-+]")


def is_pinned_version(version) -> bool:
    """True only for an immutable-looking, log-safe version string."""
    if not isinstance(version, str) \
            or _VERSION_RE.fullmatch(version) is None \
            or "*" in version or ".." in version:
        return False
    # Empty token == leading/trailing/doubled separator (v1/, v1//v2,
    # v1., v1-): a malformed ref, not a pinned version.
    tokens = _TOKEN_SPLIT_RE.split(version.casefold())
    if any(not token for token in tokens):
        return False
    # A floating alias or wildcard as ANY token makes the whole ref
    # mutable: refs/heads/main, origin/main, v1-latest, v1.x.
    return not any(token in _MUTABLE_TOKENS for token in tokens)


def is_valid_identifier(value) -> bool:
    """True only for a bounded, whitespace/control-free identifier."""
    return isinstance(value, str) and _IDENT_RE.fullmatch(value) is not None


def _clean(value, validator) -> Optional[str]:
    return value if validator(value) else None


def transition(state: str, target: str, *, backtest_passed: bool = False,
               risk_approved: bool = False, shadow_passed: bool = False,
               approved_by=None, version=None, requested_by=None) -> Dict:
    if not isinstance(state, str) or state not in _TRANS:
        raise ValueError("invalid_state")
    clean_version = _clean(version, is_pinned_version)
    clean_approver = _clean(approved_by, is_valid_identifier)
    clean_requester = _clean(requested_by, is_valid_identifier)

    def result(allowed, reason):
        return {"allowed": allowed, "reason": reason,
                "state": target if allowed else state,
                "audit_entry": {
                    "from_state": state,
                    "to_state": target if isinstance(target, str) else None,
                    "allowed": allowed, "reason": reason,
                    "version": clean_version,
                    "approved_by": clean_approver,
                    "requested_by": clean_requester,
                    "live_execution": False,
                    "live_trading_authorized": False},
                "live_execution": False,
                "live_trading_authorized": False}

    if target == "live":
        return result(False, "live_execution_disabled")
    if not isinstance(target, str) or target not in _TRANS[state]:
        return result(False, "illegal_transition")
    if requested_by is not None and clean_requester is None:
        return result(False, "requester_invalid")
    if target in ("shadow", "paper") and state in ("backtest", "shadow"):
        # Promotion (not rollback from paper) needs its gates.
        if version is None:
            return result(False, "version_required")
        if clean_version is None:
            return result(False, "version_not_pinned")
        if backtest_passed is not True:
            return result(False, "gate_not_passed")
    if target == "paper":
        if shadow_passed is not True or risk_approved is not True:
            return result(False, "gate_not_passed")
        if clean_approver is None:
            return result(False, "approval_required")
        if (clean_requester is not None
                and clean_requester.casefold() == clean_approver.casefold()):
            return result(False, "separation_of_duties")
    return result(True, "ok")
