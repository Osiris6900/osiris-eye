"""Signed, hash-chained audit checkpoints (Python signer, Rust verifier).

``phase17_audit_checkpoint`` checkpoints were unsigned, so the anchor that
was supposed to detect journal rewrites could itself be rewritten
(``external_anchor_authenticity_verified`` was hard-coded ``False``).
Here each checkpoint is HMAC-SHA256 signed over the canonical form the
Rust trust boundary verifies (``crates/risk-kernel/src/audit_checkpoint.rs``,
byte-identical message, shared golden vector in the tests) and chained to
its predecessor via ``prev_checkpoint_hash``.

Verify-before-trust: :func:`verify_signed_checkpoint` checks the signature
before believing any field, then the chain link and monotonic sequence.
When the Rust verifier is configured (``p1_rust_bridge``) its verdict must
also agree; when required but unconfigured, verification fails closed.
Unconfigured and not required is reported honestly as
``python_only`` -- never claimed as Rust-verified.

The secret (``OSIRIS_P1_TRUST_SECRET``, >=16 chars) must be operator-held
off the journal host; a secret stored beside the journal only proves
accident-integrity. Paper-only: never authorizes live trading.
"""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import datetime, timezone
from typing import Any

from . import p1_rust_bridge

SECRET_ENV = "OSIRIS_P1_TRUST_SECRET"
GENESIS_PREV_HASH = "0" * 64
_MIN_SECRET_LEN = 16


def _secret(secret: str | None) -> bytes:
    value = os.getenv(SECRET_ENV, "") if secret is None else secret
    if not isinstance(value, str) or len(value) < _MIN_SECRET_LEN:
        raise ValueError("trust_not_configured")
    return value.encode("utf-8")


def checkpoint_message(cp: dict[str, Any]) -> str:
    return (
        "osiris.audit-checkpoint.v1|{anchor_id}|{sequence}|{event_count}"
        "|{head_hash}|{prev_checkpoint_hash}|{anchored_us}"
    ).format(**cp)


def checkpoint_hash(cp: dict[str, Any]) -> str:
    return hashlib.sha256(checkpoint_message(cp).encode("utf-8")).hexdigest()


def sign_checkpoint(checkpoint: dict[str, Any], *,
                    prev_checkpoint_hash: str = GENESIS_PREV_HASH,
                    anchored_us: int | None = None,
                    secret: str | None = None) -> dict[str, Any]:
    """Sign a phase17 checkpoint dict into a chained, signed record."""
    key = _secret(secret)
    signed = {
        "schema": "osiris.audit-checkpoint.v1",
        "anchor_id": checkpoint["anchor_id"],
        "sequence": checkpoint["sequence"],
        "event_count": checkpoint["event_count"],
        "head_hash": checkpoint["head_hash"],
        "prev_checkpoint_hash": prev_checkpoint_hash,
        "anchored_us": anchored_us
        if anchored_us is not None
        else int(datetime.now(timezone.utc).timestamp() * 1_000_000),
        "external_storage_required": True,
        "live_trading_authorized": False,
    }
    _validate_shape(signed)
    signed["signature"] = hmac.new(
        key, checkpoint_message(signed).encode("utf-8"), hashlib.sha256
    ).hexdigest()
    signed["checkpoint_hash"] = checkpoint_hash(signed)
    return signed


def _validate_shape(cp: dict[str, Any]) -> None:
    def hex64(v: Any) -> bool:
        return (isinstance(v, str) and len(v) == 64
                and all(c in "0123456789abcdef" for c in v))

    anchor = cp.get("anchor_id")
    if (
        not isinstance(anchor, str) or not 1 <= len(anchor) <= 128
        or "|" in anchor or any(ord(c) < 32 or ord(c) == 127 for c in anchor)
        or type(cp.get("sequence")) is not int or cp["sequence"] < 0
        or cp.get("event_count") != cp["sequence"] + 1
        or not hex64(cp.get("head_hash"))
        or not hex64(cp.get("prev_checkpoint_hash"))
        or type(cp.get("anchored_us")) is not int or cp["anchored_us"] <= 0
    ):
        raise ValueError("audit_checkpoint_malformed")


def verify_signed_checkpoint(cp: dict[str, Any], *,
                             expected_prev_hash: str = GENESIS_PREV_HASH,
                             prev_sequence: int = -1,
                             now_us: int | None = None,
                             secret: str | None = None) -> dict[str, Any]:
    """Verify-before-trust; raises ValueError with a stable reason code."""
    key = _secret(secret)
    if not isinstance(cp, dict):
        raise ValueError("audit_checkpoint_malformed")
    _validate_shape(cp)
    signature = cp.get("signature")
    if not isinstance(signature, str):
        raise ValueError("audit_checkpoint_malformed")
    expected = hmac.new(
        key, checkpoint_message(cp).encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise ValueError("audit_checkpoint_signature_invalid")
    # Signature valid: fields may now be believed.
    if not hmac.compare_digest(cp["prev_checkpoint_hash"], expected_prev_hash):
        raise ValueError("audit_checkpoint_chain_link_mismatch")
    if cp["sequence"] <= prev_sequence:
        raise ValueError("audit_checkpoint_sequence_not_monotonic")
    now = now_us if now_us is not None else int(
        datetime.now(timezone.utc).timestamp() * 1_000_000)
    if cp["anchored_us"] > now + 5_000_000:
        raise ValueError("audit_checkpoint_anchored_in_future")
    rust = p1_rust_bridge.rust_verify_checkpoint(cp, expected_prev_hash,
                                                 prev_sequence, now)
    if not rust["ok"]:
        raise ValueError(rust["reason"])
    return {
        "status": "verified",
        "anchor_id": cp["anchor_id"],
        "sequence": cp["sequence"],
        "checkpoint_hash": checkpoint_hash(cp),
        "verification_mode": rust["mode"],
        "external_anchor_authenticity_verified": True,
        "live_trading_authorized": False,
    }
