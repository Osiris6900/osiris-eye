"""Authenticated observation -> research signal -> risk decision, paper-only.

This endpoint makes no broker calls and does not persist or execute orders.
``live_trading_authorized`` is always false in every response.

Wire contract ``osiris.paper-signal.v2`` (see docs/PAPER_SIGNAL_CONTRACT.md
and the golden vectors in tests/contracts/paper_signal_v2.json, which the
Rust p2p-node and web implementations must reproduce byte-for-byte):

- ``schema`` is required and must be exactly ``osiris.paper-signal.v2``.
  The pre-v2 unversioned format (no schema field, canonical message without
  the schema prefix) is rejected fail-closed; there is no legacy fallback.
- The HMAC-SHA256 signature covers every field that affects the risk
  decision, including quantity, current_position_notional and daily_pnl.
- Authenticated observations are single-use inside their freshness window.
- Secrets shorter than 16 characters are treated as not configured.
- The server-side paper kill switch (``OSIRIS_PAPER_KILL_SWITCH``, the
  same state the integration gate checks) is engaged by default: a
  validly signed signal is still rejected ``kill_switch_active`` until
  the operator explicitly disengages it server-side. No caller field
  can disengage it (unknown fields are rejected outright). It is
  checked before the single-use claim, so it never burns a signature;
  the claim itself precedes the risk checks.

Conformance: tests/contracts/paper_signal_v2.json carries positive,
negative, secret-length and freshness vectors consumed by the Python and
Rust tests.
"""
import hashlib
import hmac
import math
import os
import threading
import time
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .integration_gate import paper_kill_switch_engaged
from .risk import check_order
from .rust_trust_boundary import rust_verify_paper_signal, rust_verifier_status

router = APIRouter(prefix="/integration", tags=["paper-integration"])

SCHEMA = "osiris.paper-signal.v2"
MIN_SECRET_CHARS = 16
# Magnitude caps keep the fixed 8-decimal canonical form identical in
# Python, Rust and JavaScript (JS Number.toFixed switches to exponential
# notation at 1e21) and bound formatting work. They are far above the
# risk limits, so no approvable paper signal is excluded.
MAX_MAGNITUDE = 1e15
MAX_OBSERVED_AT = 4_102_444_800  # 2100-01-01T00:00:00Z
# Freshness window, boundaries inclusive; mirrored by Rust verify_at.
MAX_OBSERVATION_AGE_SECONDS = 30
MAX_OBSERVATION_FUTURE_SECONDS = 5
# Replay-cache entry lifetime: freshness window plus future skew.
REPLAY_EXPIRY_SECONDS = MAX_OBSERVATION_AGE_SECONDS + MAX_OBSERVATION_FUTURE_SECONDS
# '|' is the canonical-message separator, so it (and whitespace/control
# characters) can never appear inside a signed string field; otherwise
# field boundaries would be ambiguous across implementations.
_ID_PATTERN = r"^[A-Za-z0-9._:-]+\z"


class PaperSignalRequest(BaseModel):
    # Unknown fields are unsigned by definition; reject them instead of
    # silently ignoring data another implementation might act on.
    # No populate_by_name: the wire name is "schema" only. Accepting the
    # Python attribute name "schema_" as well would let a payload parse
    # here that Rust (deny_unknown_fields) and TypeScript reject.
    model_config = ConfigDict(extra="forbid")

    # Wire name is "schema"; the attribute avoids shadowing BaseModel.schema.
    schema_: Literal["osiris.paper-signal.v2"] = Field(alias="schema")
    peer_id: str = Field(min_length=1, max_length=128, pattern=_ID_PATTERN)
    instrument: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    observed_at: int = Field(ge=0, le=MAX_OBSERVED_AT)
    price: float = Field(gt=0, le=MAX_MAGNITUDE, allow_inf_nan=False)
    signal: float = Field(ge=-1, le=1, allow_inf_nan=False)
    quantity: float = Field(gt=0, le=MAX_MAGNITUDE, allow_inf_nan=False)
    current_position_notional: float = Field(
        default=0, ge=0, le=MAX_MAGNITUDE, allow_inf_nan=False)
    daily_pnl: float = Field(
        default=0, ge=-MAX_MAGNITUDE, le=MAX_MAGNITUDE, allow_inf_nan=False)
    signature: str = Field(pattern=r"^[0-9a-f]{64}\z")

    @field_validator(
        "price", "signal", "quantity",
        "current_position_notional", "daily_pnl", mode="before",
    )
    @classmethod
    def _reject_non_numeric(cls, value):
        # JSON true/false and numeric strings must not coerce: no signer
        # in any language emits them, and the Rust/TypeScript sides of
        # the contract reject them. JSON integers stay valid numbers.
        if isinstance(value, (bool, str)):
            raise ValueError("numeric field must be a JSON number")
        return value

    @field_validator("observed_at", mode="before")
    @classmethod
    def _reject_non_integer_time(cls, value):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("observed_at must be an integer epoch second")
        return value


def _canonical_number(value: float) -> str:
    # Normalize -0.0 to 0.0: Python/Rust format it as "-0.00000000" while
    # JavaScript emits "0.00000000", which would split the contract.
    if value == 0:
        value = 0.0
    return f"{value:.8f}"


def observation_message(request: PaperSignalRequest) -> bytes:
    """Canonical v2 wire format; fixed decimal formatting is the contract.

    Every field that affects the risk decision is signed: quantity,
    current_position_notional and daily_pnl were previously unsigned, so a
    captured observation could be resubmitted with a larger quantity or a
    doctored daily_pnl under the original signature. The schema prefix
    domain-separates v2 signatures from the rejected unversioned format.

    The request is re-validated first: pydantic models are mutable, and
    the Rust signer refuses to sign a struct whose fields were mutated
    out of contract (separator in peer_id, NaN quantity, ...). Signing
    or verifying such a mutated model must fail closed here too, not
    canonicalize values no other implementation would emit.
    """
    validated = PaperSignalRequest.model_validate(
        request.model_dump(by_alias=True))
    return (
        f"{SCHEMA}|{validated.peer_id}|{validated.instrument}|"
        f"{validated.observed_at}|{_canonical_number(validated.price)}|"
        f"{_canonical_number(validated.signal)}|"
        f"{_canonical_number(validated.quantity)}|"
        f"{_canonical_number(validated.current_position_notional)}|"
        f"{_canonical_number(validated.daily_pnl)}"
    ).encode("utf-8")


def _secret_bytes(secret: object) -> bytes | None:
    """UTF-8 secret bytes, or None if unusable. Length counts Unicode
    code points (Python len / Rust chars().count), never bytes. A secret
    that is not a str, is too short, or cannot encode as UTF-8 (e.g.
    surrogateescape bytes from a non-UTF-8 environment value) is treated
    as not configured instead of raising into a 500."""
    if not isinstance(secret, str) or len(secret) < MIN_SECRET_CHARS:
        return None
    try:
        return secret.encode("utf-8")
    except UnicodeEncodeError:
        return None


def sign_paper_signal(secret: str, request: PaperSignalRequest) -> str:
    """Signer side of the contract; refuses weak secrets fail-closed."""
    key = _secret_bytes(secret)
    if key is None:
        raise ValueError("paper-signal secret must be at least 16 characters")
    return hmac.new(key, observation_message(request), hashlib.sha256).hexdigest()


def verify_paper_signal(secret: str, request: PaperSignalRequest) -> bool:
    """Verifier side; fail-closed (False, never an exception) on weak or
    unencodable secrets and on models mutated out of contract, matching
    the Rust verify() which returns false on any sign error."""
    try:
        if _secret_bytes(secret) is None:
            return False
        return hmac.compare_digest(
            sign_paper_signal(secret, request), request.signature)
    except (ValueError, TypeError, AttributeError):
        return False


def is_fresh(observed_at: int, now: int) -> bool:
    """Freshness window, boundaries inclusive: at most 30s old, at most
    5s in the future. Mirrored by Rust PaperSignal::is_fresh/verify_at
    and pinned by the freshness vectors in the conformance file."""
    return (
        observed_at <= now + MAX_OBSERVATION_FUTURE_SECONDS
        and now - observed_at <= MAX_OBSERVATION_AGE_SECONDS
    )


# Authenticated observations are single-use inside their freshness window.
# NOTE: this cache is per-process. A multi-worker deployment must pin this
# endpoint to one worker (or move the cache to shared storage) or the same
# signed observation could be accepted once per worker. The Rust
# ReplayGuard mirrors these exact semantics (purge expired, reject
# duplicates, fail closed when full of live signatures).
_MAX_SEEN_SIGNATURES = 10000


class _ReplayGuard:
    def __init__(self, capacity: int = _MAX_SEEN_SIGNATURES):
        self._capacity = capacity
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def claim(self, signature: str, expires_at: float, now: float) -> bool:
        with self._lock:
            expired = [sig for sig, exp in self._seen.items() if exp <= now]
            for sig in expired:
                del self._seen[sig]
            if signature in self._seen:
                return False
            if len(self._seen) >= self._capacity:
                return False  # full of live signatures: fail closed
            self._seen[signature] = expires_at
            return True


_replay_guard = _ReplayGuard()


def _claim_signature(signature: str, expires_at: float, now: float) -> bool:
    return _replay_guard.claim(signature, expires_at, now)


def _response(approved: bool, reason: str, **extra) -> dict:
    return {
        "approved": approved,
        "reason": reason,
        "mode": "paper_only",
        "schema": SCHEMA,
        "live_trading_authorized": False,
        **extra,
    }


@router.post("/paper-signal")
def evaluate_paper_signal(request: PaperSignalRequest):
    """Fail closed on missing trust config, bad signature, stale feed and risk."""
    secret = os.getenv("OSIRIS_OBSERVATION_HMAC_KEY", "")
    allowed = {peer.strip() for peer in os.getenv("OSIRIS_TRUSTED_PEERS", "").split(",") if peer.strip()}
    if _secret_bytes(secret) is None or not allowed:
        return _response(False, "trust_not_configured")
    # Same server-side kill switch as the integration gate, checked
    # before signature/replay handling so an engaged switch rejects
    # even a valid HMAC and never burns the single-use claim.
    if paper_kill_switch_engaged():
        return _response(False, "kill_switch_active",
                         kill_switch={"server_engaged": True})
    if request.peer_id not in allowed:
        return _response(False, "untrusted_peer")
    if not verify_paper_signal(secret, request):
        return _response(False, "invalid_observation_signature")
    now = int(time.time())
    if not is_fresh(request.observed_at, now):
        return _response(False, "stale_or_future_observation")
    # Rust trust boundary: when the digest-pinned Rust verifier is
    # configured (or required), its verdict must agree before the
    # single-use claim, so a disagreement never burns the signature.
    rust_ok, rust_reason = rust_verify_paper_signal(
        request.model_dump(by_alias=True), now=now)
    if not rust_ok:
        return _response(False, rust_reason,
                         rust_verifier=rust_verifier_status())
    # Claimed before the risk checks on purpose: a risk-rejected signal
    # is still consumed, so it cannot be resubmitted until it expires.
    if not _claim_signature(
            request.signature, request.observed_at + REPLAY_EXPIRY_SECONDS, now):
        return _response(False, "observation_replayed")
    if not math.isfinite(request.price * request.quantity):
        return _response(False, "invalid_notional")
    if request.signal <= 0:
        return _response(False, "research_signal_abstains")
    approved, reason = check_order(
        quantity=request.quantity, price=request.price,
        current_position_notional=request.current_position_notional,
        daily_pnl=request.daily_pnl,
    )
    return _response(
        approved, reason, instrument=request.instrument,
        notional=request.quantity * request.price,
    )
