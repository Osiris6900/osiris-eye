"""Fail-closed, paper-only integration gate bound to verifiable evidence.

R3 hardening (breaking change, see docs/INTEGRATION_GATE_EVIDENCE.md):
approvals are no longer self-asserted booleans. Each approval must arrive as
an HMAC-SHA256 attestation from a server-configured trusted actor, bound to
a subject and an artifact hash, with a bounded issued/expiry window checked
against the *server* clock. Observation and risk attestations are bound to
hashes the server recomputes from the request itself, so tampering with
price/quantity after signing invalidates the evidence. Event age is bounded
against server time (a caller-supplied ``as_of`` near an ancient event no
longer replays it), ``max_age_seconds`` is capped server-side, the kill
switch is operator-controlled server-side (callers may only engage it), and
observation attestations are single-use.

Trust configuration (all required, otherwise ``trust_not_configured``):
  OSIRIS_INTEGRATION_GATE_SECRET     HMAC secret, >= 16 chars
  OSIRIS_INTEGRATION_TRUSTED_SOURCES comma-separated observation sources
  OSIRIS_INTEGRATION_TRUSTED_ACTORS  comma-separated license/model/risk actors
  OSIRIS_PAPER_KILL_SWITCH           "disengaged"/"off"/"false"/"0" to allow
                                     paper intents; anything else (incl.
                                     unset) leaves the switch engaged.

This endpoint never executes orders: live execution is always disabled.
"""
import hashlib
import hmac
import os
import threading
from datetime import datetime, timezone
from math import isfinite
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field, field_validator

router = APIRouter(prefix="/platform/integration", tags=["paper-integration"])

HARD_MAX_AGE_SECONDS = 300.0
CLOCK_SKEW_SECONDS = 5.0
_MAX_ATTESTATION_LIFETIME = {
    "observation": 600.0,
    "license": 86400.0,
    "model_approval": 86400.0,
    "risk_approval": 86400.0,
}
_COARSE_REASON = {
    "observation": "untrusted_observation",
    "license": "data_not_licensed",
    "model_approval": "model_not_approved",
    "risk_approval": "risk_not_approved",
}
_HEX64 = r"^[0-9a-f]{64}$"


def _reject_separator(value):
    # '|' is the canonical-message separator: an actor/subject/source/
    # model_id containing it makes signed field boundaries ambiguous
    # (actor "a|b" + subject "c" signs identically to "a" + "b|c").
    if isinstance(value, str) and (
            "|" in value or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("identifier must not contain '|' or control characters")
    return value


def _reject_coerced_number(value):
    # bool/string must not coerce to a signed numeric field (price=true
    # became 1.0); the paper-signal contract rejects the same coercions.
    if isinstance(value, (bool, str)):
        raise ValueError("numeric field must be a JSON number")
    return value


class Attestation(BaseModel):
    role: Literal["observation", "license", "model_approval", "risk_approval"]
    actor: str = Field(min_length=1, max_length=128)
    subject: str = Field(min_length=1, max_length=256)
    artifact_sha256: str = Field(pattern=_HEX64)
    issued_at: datetime
    expires_at: datetime
    signature: str = Field(pattern=_HEX64)

    @field_validator("actor", "subject", mode="before")
    @classmethod
    def _check_ids(cls, value):
        return _reject_separator(value)


class VerifiedObservation(BaseModel):
    source: str = Field(min_length=1, max_length=128)
    available_at: datetime
    event_time: datetime
    price: float = Field(gt=0, allow_inf_nan=False)
    evidence: Attestation | None = None
    license_evidence: Attestation | None = None

    @field_validator("source", mode="before")
    @classmethod
    def _check_source(cls, value):
        return _reject_separator(value)

    @field_validator("price", mode="before")
    @classmethod
    def _check_price(cls, value):
        return _reject_coerced_number(value)


class ResearchIntent(BaseModel):
    model_id: str = Field(min_length=1, max_length=256)
    quantity: float = Field(gt=0, allow_inf_nan=False)
    max_notional: float = Field(gt=0, allow_inf_nan=False)
    model_evidence: Attestation | None = None

    @field_validator("model_id", mode="before")
    @classmethod
    def _check_model(cls, value):
        return _reject_separator(value)

    @field_validator("quantity", "max_notional", mode="before")
    @classmethod
    def _check_numbers(cls, value):
        return _reject_coerced_number(value)


class PaperGateRequest(BaseModel):
    observation: VerifiedObservation
    intent: ResearchIntent
    risk_evidence: Attestation | None = None
    as_of: datetime
    max_age_seconds: float = Field(default=30, ge=0, le=86400,
                                   allow_inf_nan=False)
    # Caller may only *engage* the kill switch; disengaging is server-side.
    kill_switch: bool = True

    @field_validator("max_age_seconds", mode="before")
    @classmethod
    def _check_age(cls, value):
        return _reject_coerced_number(value)

    @field_validator("kill_switch", mode="before")
    @classmethod
    def _check_kill_switch(cls, value):
        if not isinstance(value, bool):
            raise ValueError("kill_switch must be a boolean")
        return value


def _server_now() -> datetime:
    return datetime.now(timezone.utc)


def _epoch_us(value: datetime) -> int:
    delta = value.astimezone(timezone.utc) - datetime(1970, 1, 1,
                                                      tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def observation_artifact_hash(source: str, event_time: datetime,
                              available_at: datetime, price: float) -> str:
    """Hash an observation attestation must bind to (server-recomputed)."""
    msg = (f"osiris.observation.v2|{source}|{_epoch_us(event_time)}|"
           f"{_epoch_us(available_at)}|{price:.8f}")
    return hashlib.sha256(msg.encode("utf-8")).hexdigest()


def intent_artifact_hash(model_id: str, quantity: float,
                         max_notional: float) -> str:
    """Hash a risk attestation must bind to (server-recomputed)."""
    msg = (f"osiris.paper-intent.v2|{model_id}|{quantity:.8f}|"
           f"{max_notional:.8f}")
    return hashlib.sha256(msg.encode("utf-8")).hexdigest()


def _attestation_fields(att) -> dict:
    if isinstance(att, Attestation):
        return att.model_dump()
    return dict(att)


def attestation_message(att) -> bytes:
    """Canonical signed form. Timestamps are epoch microseconds (UTC)."""
    f = _attestation_fields(att)
    issued, expires = f["issued_at"], f["expires_at"]
    if isinstance(issued, str):
        issued = datetime.fromisoformat(issued)
    if isinstance(expires, str):
        expires = datetime.fromisoformat(expires)
    return (f"osiris.integration-gate.v2|{f['role']}|{f['actor']}|"
            f"{f['subject']}|{f['artifact_sha256']}|{_epoch_us(issued)}|"
            f"{_epoch_us(expires)}").encode("utf-8")


def attestation_signature(secret: str, att) -> str:
    """Signer helper for trusted actors; the gate only verifies."""
    return hmac.new(secret.encode("utf-8"), attestation_message(att),
                    hashlib.sha256).hexdigest()


# Observation attestations are single-use inside their validity window.
_seen_signatures: dict = {}
_seen_lock = threading.Lock()
_MAX_SEEN_SIGNATURES = 10000


def _claim_signature(signature: str, expires_epoch: float, now_epoch: float) -> bool:
    with _seen_lock:
        for sig in [s for s, exp in _seen_signatures.items() if exp <= now_epoch]:
            del _seen_signatures[sig]
        if signature in _seen_signatures:
            return False
        if len(_seen_signatures) >= _MAX_SEEN_SIGNATURES:
            return False  # full of live signatures: fail closed
        _seen_signatures[signature] = expires_epoch
        return True


def _csv_env(name: str) -> set:
    return {v.strip() for v in os.getenv(name, "").split(",") if v.strip()}


def _check_attestation(att, role, subject, trusted_actors, secret, now,
                       expected_artifact=None) -> list:
    """Return specific failure reasons ([] = evidence valid)."""
    if att is None:
        return [f"{role}_evidence_missing"]
    reasons = []
    if att.role != role:
        reasons.append(f"{role}_evidence_role_mismatch")
    if att.subject != subject:
        reasons.append(f"{role}_evidence_subject_mismatch")
    if att.actor not in trusted_actors:
        reasons.append(f"{role}_actor_untrusted")
    if expected_artifact is not None and not hmac.compare_digest(
            att.artifact_sha256, expected_artifact):
        reasons.append(f"{role}_artifact_hash_mismatch")
    if any(t.tzinfo is None or t.utcoffset() is None
           for t in (att.issued_at, att.expires_at)):
        reasons.append(f"{role}_evidence_timezone_required")
    else:
        lifetime = (att.expires_at - att.issued_at).total_seconds()
        if lifetime <= 0 or lifetime > _MAX_ATTESTATION_LIFETIME[role]:
            reasons.append(f"{role}_evidence_lifetime_invalid")
        if (att.issued_at - now).total_seconds() > CLOCK_SKEW_SECONDS:
            reasons.append(f"{role}_evidence_issued_in_future")
        if att.expires_at <= now:
            reasons.append(f"{role}_evidence_expired")
    if secret:
        expected = attestation_signature(secret, att)
        if not hmac.compare_digest(expected, att.signature):
            reasons.append(f"{role}_evidence_signature_invalid")
    return reasons


@router.post("/paper-gate")
def paper_gate(request: PaperGateRequest):
    obs, intent = request.observation, request.intent
    now = _server_now()
    reasons = []

    secret = os.getenv("OSIRIS_INTEGRATION_GATE_SECRET", "")
    trusted_sources = _csv_env("OSIRIS_INTEGRATION_TRUSTED_SOURCES")
    trusted_actors = _csv_env("OSIRIS_INTEGRATION_TRUSTED_ACTORS")
    if len(secret) < 16 or not trusted_sources or not trusted_actors:
        reasons.append("trust_not_configured")
        secret = secret if len(secret) >= 16 else ""

    naive = [t for t in (obs.available_at, obs.event_time, request.as_of)
             if t.tzinfo is None or t.utcoffset() is None]
    effective_max_age = min(request.max_age_seconds, HARD_MAX_AGE_SECONDS)
    if naive:
        reasons.append("timezone_required")
    else:
        if obs.event_time > obs.available_at:
            reasons.append("point_in_time_violation")
        if obs.available_at > request.as_of:
            reasons.append("point_in_time_violation")
        if (request.as_of - now).total_seconds() > CLOCK_SKEW_SECONDS:
            reasons.append("as_of_in_future")
        if (obs.available_at - now).total_seconds() > CLOCK_SKEW_SECONDS:
            reasons.append("point_in_time_violation")
        # Freshness is anchored to the server clock, not caller as_of, and
        # bounds event age as well as availability age.
        if (now - request.as_of).total_seconds() > effective_max_age:
            reasons.append("stale_as_of")
        if (now - obs.available_at).total_seconds() > effective_max_age:
            reasons.append("stale_observation")
        if (now - obs.event_time).total_seconds() > effective_max_age:
            reasons.append("stale_event")
        if (obs.available_at - obs.event_time).total_seconds() > effective_max_age:
            reasons.append("stale_event")

    obs_artifact = intent_artifact = None
    if not naive:
        obs_artifact = observation_artifact_hash(
            obs.source, obs.event_time, obs.available_at, obs.price)
        intent_artifact = intent_artifact_hash(
            intent.model_id, intent.quantity, intent.max_notional)

    checks = [
        ("observation", obs.evidence, obs.source, trusted_sources, obs_artifact),
        ("license", obs.license_evidence, obs.source, trusted_actors, None),
        ("model_approval", intent.model_evidence, intent.model_id,
         trusted_actors, None),
        ("risk_approval", request.risk_evidence, intent.model_id,
         trusted_actors, intent_artifact),
    ]
    # Observation signer must be the source itself, not just any trusted peer.
    if obs.evidence is not None and obs.evidence.actor != obs.source:
        reasons.append("observation_actor_source_mismatch")
        reasons.append(_COARSE_REASON["observation"])
    for role, att, subject, trusted, artifact in checks:
        failures = _check_attestation(att, role, subject, trusted, secret,
                                      now, artifact)
        if failures:
            reasons.extend(failures)
            reasons.append(_COARSE_REASON[role])

    if (intent.model_evidence is not None and request.risk_evidence is not None
            and intent.model_evidence.actor == request.risk_evidence.actor):
        reasons.append("separation_of_duties_violation")
        reasons.append(_COARSE_REASON["risk_approval"])

    server_kill = os.getenv("OSIRIS_PAPER_KILL_SWITCH", "").strip().lower() \
        not in {"disengaged", "off", "false", "0"}
    if server_kill or request.kill_switch:
        reasons.append("kill_switch_active")

    notional = obs.price * intent.quantity
    if not isfinite(notional) or notional > intent.max_notional:
        reasons.append("notional_limit")

    reasons = list(dict.fromkeys(reasons))
    allowed = not reasons
    if allowed:
        # Claim last, atomically: a blocked attempt must not burn evidence,
        # and concurrent replays cannot both pass.
        if not _claim_signature(obs.evidence.signature,
                                obs.evidence.expires_at.timestamp(),
                                now.timestamp()):
            allowed = False
            reasons = ["observation_replayed", _COARSE_REASON["observation"]]

    evidence_summary = {}
    for role, att, *_ in checks:
        if att is not None:
            evidence_summary[role] = {
                "actor": att.actor, "subject": att.subject,
                "artifact_sha256": att.artifact_sha256,
                "expires_at": att.expires_at.isoformat(),
            }
    return {
        "status": "paper_eligible" if allowed else "blocked",
        "paper_intent_allowed": allowed,
        "live_execution_enabled": False,
        "live_trading_authorized": False,
        "order_submitted": False,
        "reasons": reasons,
        "model_id": intent.model_id,
        "source": obs.source,
        "server_time": now.isoformat(),
        "effective_max_age_seconds": effective_max_age,
        "kill_switch": {"server_engaged": server_kill,
                        "caller_engaged": request.kill_switch},
        "evidence": evidence_summary,
    }
