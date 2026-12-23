"""Operator-held audit checkpoints for rollback/truncation detection.

A checkpoint must be copied to an independently controlled system. Keeping it
only beside the SQLite journal does not protect against privileged rewrites.

Production wiring (Ed25519 v2): :func:`create_signed_audit_checkpoint_v2`
signs the checkpoint core through Rust key custody
(``audit_checkpoint_signing.sign_checkpoint_ed25519``; the private seed
never enters Python) and :func:`verify_audit_checkpoint` dispatches v2
records to the Rust-authoritative verifier before trusting any field,
then checks the journal sequence/hash. Only that path may report
``external_anchor_authenticity_verified=True``. Unconfigured custody or
verifier fails closed -- there is no fallback to the unsigned record or
to the v1 HMAC signer. The unsigned :func:`create_audit_checkpoint`
core remains only for phase18 bundle compatibility and is labelled
unsigned; verifying it never claims anchor authenticity.

Paper-only: every record/result carries
``live_trading_authorized=False``; nothing here enables live trading.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from . import audit_checkpoint_signing
from .phase16_durable_audit import DurableAuditStore

SIGNER_ID_ENV = "OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID"


def create_audit_checkpoint(store: DurableAuditStore, anchor_id: str,
                            anchored_at: str | None = None) -> dict[str, Any]:
    """Unsigned checkpoint core (phase18 bundle compat only).

    Not an authenticity anchor by itself: production checkpoint
    creation goes through :func:`create_signed_audit_checkpoint_v2`.
    """
    if not isinstance(anchor_id, str) or not anchor_id.strip():
        raise ValueError("anchor_id must be non-empty")
    verified = store.verify()
    if verified["status"] != "valid":
        raise ValueError("cannot checkpoint an invalid audit journal")
    if verified["event_count"] == 0:
        raise ValueError("cannot checkpoint an empty audit journal")
    return {
        "schema_version": 1,
        "anchor_id": anchor_id,
        "anchored_at": anchored_at or datetime.now(timezone.utc).isoformat(),
        "sequence": verified["event_count"] - 1,
        "head_hash": verified["head_hash"],
        "event_count": verified["event_count"],
        "algorithm": "sha256",
        "storage": "sqlite",
        "external_storage_required": True,
        "signed": False,
        "live_trading_authorized": False,
    }


def create_signed_audit_checkpoint_v2(
        store: DurableAuditStore, anchor_id: str,
        prev_checkpoint_hash: str = audit_checkpoint_signing.GENESIS_PREV_HASH,
        anchored_us: int | None = None) -> dict[str, Any]:
    """Create an Ed25519 v2 signed, hash-chained checkpoint.

    Signer identity comes from operator configuration
    (``OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID``), never from the request.
    Missing signer or unconfigured Rust key custody raises a stable
    ``ValueError`` -- never a silent downgrade to unsigned/v1.
    """
    signer_id = os.getenv(SIGNER_ID_ENV, "").strip()
    if not signer_id:
        raise ValueError("audit_checkpoint_signer_not_configured")
    if not isinstance(prev_checkpoint_hash, str):
        raise ValueError("audit_checkpoint_malformed")
    core = create_audit_checkpoint(store, anchor_id)
    return audit_checkpoint_signing.sign_checkpoint_ed25519(
        core, signer_id=signer_id,
        prev_checkpoint_hash=prev_checkpoint_hash,
        anchored_us=anchored_us)


def _journal_issues(store: DurableAuditStore,
                    checkpoint: dict[str, Any]) -> tuple[list[str], int]:
    journal = store.verify()
    with store._connect() as db:
        row = db.execute(
            "SELECT event_hash FROM audit_events WHERE sequence = ?",
            (checkpoint["sequence"],),
        ).fetchone()
    issues = []
    if journal["status"] != "valid":
        issues.append("journal_integrity_failure")
    if row is None:
        issues.append("checkpoint_sequence_missing_possible_rollback")
    elif row["event_hash"] != checkpoint["head_hash"]:
        issues.append("checkpoint_hash_mismatch")
    if journal["event_count"] < checkpoint["event_count"]:
        issues.append("journal_shorter_than_checkpoint")
    return issues, journal["event_count"]


def verify_audit_checkpoint(
        store: DurableAuditStore, checkpoint: dict[str, Any], *,
        expected_prev_checkpoint_hash: str = (
            audit_checkpoint_signing.GENESIS_PREV_HASH),
        prev_sequence: int = -1) -> dict[str, Any]:
    """Verify a checkpoint against the journal.

    Ed25519 v2 records are signature-verified first (Rust-authoritative,
    operator-pinned key/signer; fails closed unconfigured) and only
    then matched against the journal; authenticity is ``True`` only
    when both pass. Unsigned records keep authenticity ``False``.
    A record claiming any other schema is rejected, never downgraded.
    """
    if isinstance(checkpoint, dict) and "schema" in checkpoint:
        if checkpoint.get("schema") != audit_checkpoint_signing.ED25519_SCHEMA:
            raise ValueError("audit_checkpoint_malformed")
        # Verify-before-trust: raises ValueError with a stable reason
        # code on signature/chain/config failure.
        verified = audit_checkpoint_signing.verify_signed_checkpoint_ed25519(
            checkpoint, expected_prev_hash=expected_prev_checkpoint_hash,
            prev_sequence=prev_sequence)
        issues, current_count = _journal_issues(store, checkpoint)
        return {
            "status": "matched" if not issues else "checkpoint_mismatch",
            "anchor_id": checkpoint["anchor_id"],
            "signer_id": verified["signer_id"],
            "checkpoint_hash": verified["checkpoint_hash"],
            "verification_mode": verified["verification_mode"],
            "checkpoint_event_count": checkpoint["event_count"],
            "current_event_count": current_count,
            "issues": issues,
            "external_anchor_authenticity_verified": not issues,
            "new_risk_allowed": False,
            "live_execution_enabled": False,
            "live_trading_authorized": False,
        }
    required = ("anchor_id", "sequence", "head_hash", "event_count", "algorithm")
    if not isinstance(checkpoint, dict) or any(k not in checkpoint for k in required):
        raise ValueError("checkpoint is missing required fields")
    if checkpoint["algorithm"] != "sha256":
        raise ValueError("unsupported checkpoint algorithm")
    if not isinstance(checkpoint["sequence"], int) or checkpoint["sequence"] < 0:
        raise ValueError("checkpoint sequence must be a non-negative integer")
    if checkpoint["event_count"] != checkpoint["sequence"] + 1:
        raise ValueError("checkpoint event_count does not match sequence")
    issues, current_count = _journal_issues(store, checkpoint)
    return {
        "status": "matched" if not issues else "checkpoint_mismatch",
        "anchor_id": checkpoint["anchor_id"],
        "checkpoint_event_count": checkpoint["event_count"],
        "current_event_count": current_count,
        "issues": issues,
        "external_anchor_authenticity_verified": False,
        "new_risk_allowed": False,
        "live_execution_enabled": False,
        "live_trading_authorized": False,
    }
