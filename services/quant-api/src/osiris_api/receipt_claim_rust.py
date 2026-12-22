"""Runtime wiring for the Rust receipt-claim verifier (paper-only).

``claim_receipt_paper_order`` was a Python-only decision. This bridge
makes Rust the claim decision check when the operator configures it,
following the digest-pinned pattern of ``rust_trust_boundary``:

- ``OSIRIS_RECEIPT_CLAIM_VERIFIER_BIN`` +
  ``OSIRIS_RECEIPT_CLAIM_VERIFIER_SHA256``: the ``receipt-claim-verify``
  binary is digest-pinned and invoked with the full claim material on
  stdin before the atomic SQLite claim; any rejection, disagreement,
  timeout or malformed verdict fails closed and no claim is taken.
- ``OSIRIS_RECEIPT_CLAIM_VERIFIER_REQUIRED=1``: fail closed when the
  binary (or the claim material) is not configured, instead of silently
  falling back to Python-only.
- Neither set: legacy Python-only behaviour, reported honestly by
  :func:`receipt_claim_verifier_status` as ``python_only`` -- never
  claimed as Rust-verified.

The claim digest is unkeyed SHA-256 over fixed-order material lines
(identical encoding in ``services/p2p-node/src/receipt_claim.rs``): it
binds the material together so a field changed after the digest was
computed is rejected by Rust. It is not a signature and does not
authorize live trading; the SQLite claim stays the atomic replay
arbiter under concurrency.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

BIN_ENV = "OSIRIS_RECEIPT_CLAIM_VERIFIER_BIN"
SHA_ENV = "OSIRIS_RECEIPT_CLAIM_VERIFIER_SHA256"
REQUIRED_ENV = "OSIRIS_RECEIPT_CLAIM_VERIFIER_REQUIRED"
CLAIM_SCHEMA = "osiris.receipt-claim.v1"
_TIMEOUT_SECONDS = 5
_MAX_OUTPUT_BYTES = 4096
_DIGEST_FIELDS = (
    "event_id",
    "paper_order_trace_id",
    "message_id",
    "sender_peer_id",
    "recipient_peer_id",
    "envelope_sha256",
    "strategy_id",
    "observation_key",
    "side",
    "quantity",
    "price",
    "fee",
    "intent_status",
    "fingerprint",
    "accepted_at",
    "now",
    "max_age_seconds",
    "live_execution",
    "broker_order_submitted",
)
_REASONS = frozenset({
    "receipt_claim_schema_invalid",
    "receipt_claim_live_refused",
    "receipt_claim_identifier_invalid",
    "receipt_claim_peer_conflict",
    "receipt_claim_digest_invalid",
    "receipt_claim_status_invalid",
    "receipt_claim_side_invalid",
    "receipt_claim_amount_invalid",
    "receipt_claim_not_current",
    "receipt_claim_tampered",
    "receipt_order_already_claimed",
})


def receipt_claim_verifier_status() -> dict:
    configured = bool(os.getenv(BIN_ENV, "").strip()
                      and os.getenv(SHA_ENV, "").strip())
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "mode": "rust_and_python" if configured else "python_only",
        "live_trading_authorized": False,
    }


def receipt_claim_digest(material: dict) -> str:
    """SHA-256 over the fixed-order material lines Rust recomputes."""
    lines = [CLAIM_SCHEMA]
    for field in _DIGEST_FIELDS:
        value = material[field]
        if isinstance(value, bool):
            value = "true" if value else "false"
        lines.append(f"{field}={value}")
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def build_receipt_claim_material(
    *,
    event: dict,
    trace_id: str,
    fingerprint: str,
    strategy_id: str,
    observation_key: str,
    side: str,
    quantity: str,
    price: str,
    fee: str,
    intent_status: str,
    now: int,
    max_age_seconds: int,
) -> dict:
    """Assemble the exact material Rust validates, digest included."""
    material = {
        "schema": CLAIM_SCHEMA,
        "event_id": event.get("event_id"),
        "paper_order_trace_id": trace_id,
        "message_id": event.get("message_id"),
        "sender_peer_id": event.get("sender_peer_id"),
        "recipient_peer_id": event.get("recipient_peer_id"),
        "envelope_sha256": event.get("envelope_sha256"),
        "strategy_id": strategy_id,
        "observation_key": observation_key,
        "side": side,
        "quantity": quantity,
        "price": price,
        "fee": fee,
        "intent_status": intent_status,
        "fingerprint": fingerprint,
        "accepted_at": event.get("accepted_at"),
        "now": now,
        "max_age_seconds": max_age_seconds,
        "live_execution": False,
        "broker_order_submitted": False,
        "existing_claim": None,
    }
    material["claim_digest"] = receipt_claim_digest(material)
    return material


def rust_verify_receipt_claim(material: dict | None) -> tuple[bool, str]:
    """Return (ok, reason). ok=True only on a verified Rust verdict, or
    when unconfigured and not required (legacy Python-only)."""
    status = receipt_claim_verifier_status()
    if not status["configured"]:
        if status["required"]:
            return False, "rust_receipt_claim_verifier_unavailable"
        return True, "rust_receipt_claim_verifier_not_configured"
    if not isinstance(material, dict):
        return False, "receipt_claim_material_required"
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return False, "rust_receipt_claim_verifier_unavailable"
        result = subprocess.run(
            [str(binary)],
            input=json.dumps(material, separators=(",", ":")).encode(),
            capture_output=True, timeout=_TIMEOUT_SECONDS,
            check=False, env={},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "rust_receipt_claim_verifier_unavailable"
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode not in (0, 2):
        return False, "rust_receipt_claim_verifier_unavailable"
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return False, "rust_receipt_claim_verifier_unavailable"
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != "osiris.receipt-claim-verify.v1"
            or verdict.get("live_trading_authorized") is not False
            or type(verdict.get("verified")) is not bool
            or verdict.get("decision") not in ("new", "identical_replay", "rejected")):
        return False, "rust_receipt_claim_verifier_unavailable"
    if result.returncode == 0 and verdict["verified"]:
        return True, "rust_verified"
    reason = verdict.get("reason")
    if reason in _REASONS:
        return False, reason
    return False, "rust_receipt_claim_verifier_disagreement"
