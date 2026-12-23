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
accident-integrity.

Ed25519 v2 (preferred): :func:`sign_checkpoint_ed25519` /
:func:`verify_signed_checkpoint_ed25519` upgrade the same chained
checkpoint to asymmetric signing. The private seed lives only in Rust
key custody (``OSIRIS_AUDIT_CHECKPOINT_KEY_FILE``, a 0600 file the
``key-custody`` binary reads; Python passes a path, never key bytes,
and has no fallback signer). Verification is Rust-authoritative with
no Python-only mode: the pinned public key
(``OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX``) and expected signer
(``OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID``) come from operator
configuration, never from the record, and an unconfigured verifier
fails closed. A verifier host therefore holds no signing material
and cannot forge checkpoints — the v1 shared-secret limit above does
not apply to v2. Paper-only: never authorizes live trading.
"""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import datetime, timezone
from typing import Any

from . import key_custody_rust_bridge, p1_rust_bridge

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


# --- Ed25519 v2 -----------------------------------------------------------

ED25519_SCHEMA = "osiris.audit-checkpoint.v2-ed25519"


def checkpoint_message_ed25519(cp: dict[str, Any]) -> str:
    return (
        "osiris.audit-checkpoint.v2-ed25519|{anchor_id}|{signer_id}"
        "|{sequence}|{event_count}|{head_hash}|{prev_checkpoint_hash}"
        "|{anchored_us}"
    ).format(**cp)


def checkpoint_hash_ed25519(cp: dict[str, Any]) -> str:
    return hashlib.sha256(
        checkpoint_message_ed25519(cp).encode("utf-8")).hexdigest()


def _validate_shape_ed25519(cp: dict[str, Any]) -> None:
    signer = cp.get("signer_id")
    if (not isinstance(signer, str) or not 1 <= len(signer) <= 128
            or "|" in signer
            or any(ord(c) < 32 or ord(c) == 127 for c in signer)):
        raise ValueError("audit_checkpoint_malformed")
    _validate_shape(cp)


def sign_checkpoint_ed25519(checkpoint: dict[str, Any], *,
                            signer_id: str,
                            prev_checkpoint_hash: str = GENESIS_PREV_HASH,
                            anchored_us: int | None = None,
                            ) -> dict[str, Any]:
    """Sign a checkpoint with the Rust-custody Ed25519 key.

    Python never holds the private seed; unconfigured custody fails
    closed (no HMAC or Python-key fallback).
    """
    signed = {
        "schema": ED25519_SCHEMA,
        "anchor_id": checkpoint["anchor_id"],
        "signer_id": signer_id,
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
    _validate_shape_ed25519(signed)
    ok, reason, result = key_custody_rust_bridge.rust_sign_audit_checkpoint(
        signer_id=signed["signer_id"], anchor_id=signed["anchor_id"],
        sequence=signed["sequence"], event_count=signed["event_count"],
        head_hash=signed["head_hash"],
        prev_checkpoint_hash=signed["prev_checkpoint_hash"],
        anchored_us=signed["anchored_us"])
    if not ok:
        raise ValueError(reason)
    # The hash Rust signed over must be the hash Python chains to;
    # disagreement is a boundary failure, never a pass.
    if result["checkpoint_hash"] != checkpoint_hash_ed25519(signed):
        raise ValueError("rust_key_custody_disagreement")
    signed["signature"] = result["signature_hex"]
    signed["public_key_hex"] = result["public_key_hex"]
    signed["checkpoint_hash"] = result["checkpoint_hash"]
    return signed


def verify_signed_checkpoint_ed25519(cp: dict[str, Any], *,
                                     expected_prev_hash: str = GENESIS_PREV_HASH,
                                     prev_sequence: int = -1,
                                     now_us: int | None = None,
                                     ) -> dict[str, Any]:
    """Verify-before-trust, Rust-authoritative; raises ValueError.

    No Python-only mode exists for v2: without the pinned Rust
    verifier + pinned public key/signer configuration this fails
    closed. The record's own ``public_key_hex`` is informational only;
    if it disagrees with the operator pin the record is refused.
    """
    if not isinstance(cp, dict) or cp.get("schema") != ED25519_SCHEMA:
        raise ValueError("audit_checkpoint_malformed")
    _validate_shape_ed25519(cp)
    signature = cp.get("signature")
    if not isinstance(signature, str) or len(signature) != 128 \
            or any(c not in "0123456789abcdef" for c in signature):
        raise ValueError("audit_checkpoint_malformed")
    pinned = os.getenv(p1_rust_bridge.VERIFYING_KEY_ENV, "").strip().lower()
    claimed = cp.get("public_key_hex")
    if claimed is not None and pinned and claimed != pinned:
        raise ValueError("audit_checkpoint_signer_mismatch")
    now = now_us if now_us is not None else int(
        datetime.now(timezone.utc).timestamp() * 1_000_000)
    rust = p1_rust_bridge.rust_verify_checkpoint_ed25519(
        cp, expected_prev_hash, prev_sequence, now)
    if not rust["ok"]:
        raise ValueError(rust["reason"])
    # Rust verified signature + chain + monotonicity + freshness;
    # only now are the fields believed.
    return {
        "status": "verified",
        "anchor_id": cp["anchor_id"],
        "signer_id": cp["signer_id"],
        "sequence": cp["sequence"],
        "checkpoint_hash": checkpoint_hash_ed25519(cp),
        "verification_mode": rust["mode"],
        "external_anchor_authenticity_verified": True,
        "live_trading_authorized": False,
    }
