import pytest

from osiris_api.phase16_durable_audit import DurableAuditStore
from osiris_api.phase17_audit_checkpoint import (
    create_audit_checkpoint, verify_audit_checkpoint,
)


def event(event_id):
    return {"event_id": event_id, "timestamp": "2026-11-03T00:00:00Z",
            "actor": "operator", "action": "risk_gate", "details": {"allowed": False}}


def test_checkpoint_matches_and_survives_later_appends(tmp_path):
    store = DurableAuditStore(str(tmp_path / "audit.db"))
    store.append(event("a"))
    store.append(event("b"))
    checkpoint = create_audit_checkpoint(store, "vault-2026-11-03")
    store.append(event("c"))
    result = verify_audit_checkpoint(store, checkpoint)
    assert result["status"] == "matched"
    assert result["current_event_count"] == 3
    assert result["live_execution_enabled"] is False


def test_checkpoint_detects_truncation(tmp_path):
    path = str(tmp_path / "audit.db")
    store = DurableAuditStore(path)
    store.append(event("a"))
    store.append(event("b"))
    checkpoint = create_audit_checkpoint(store, "external-copy")
    with store._connect() as db:
        db.execute("DELETE FROM audit_events WHERE sequence = 1")
    result = verify_audit_checkpoint(store, checkpoint)
    assert result["status"] == "checkpoint_mismatch"
    assert "checkpoint_sequence_missing_possible_rollback" in result["issues"]


def test_checkpoint_rejects_invalid_journal_and_bad_input(tmp_path):
    store = DurableAuditStore(str(tmp_path / "audit.db"))
    with pytest.raises(ValueError, match="empty"):
        create_audit_checkpoint(store, "anchor")
    with pytest.raises(ValueError, match="missing"):
        verify_audit_checkpoint(store, {})


# --- Ed25519 v2 production wiring (paper-only, fail-closed) ---

from osiris_api import audit_checkpoint_signing as acs
from osiris_api import key_custody_rust_bridge as custody
from osiris_api import p1_rust_bridge as p1
from osiris_api.phase17_audit_checkpoint import (
    create_signed_audit_checkpoint_v2,
)

_SIGNER = "audit-signer-1"
_PUBLIC_KEY = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
_ANCHORED_US = 1_800_000_000_000_000


def _store(tmp_path, count=2):
    store = DurableAuditStore(str(tmp_path / "audit.db"))
    for i in range(count):
        store.append(event(chr(ord("a") + i)))
    return store


def _mock_custody_sign(monkeypatch):
    def fake_sign(**kwargs):
        record = {"anchor_id": kwargs["anchor_id"],
                  "signer_id": kwargs["signer_id"],
                  "sequence": kwargs["sequence"],
                  "event_count": kwargs["event_count"],
                  "head_hash": kwargs["head_hash"],
                  "prev_checkpoint_hash": kwargs["prev_checkpoint_hash"],
                  "anchored_us": kwargs["anchored_us"]}
        return True, "rust_audit_checkpoint_signed", {
            "public_key_hex": _PUBLIC_KEY,
            "signature_hex": "ab" * 64,
            "checkpoint_hash": acs.checkpoint_hash_ed25519(record)}
    monkeypatch.setattr(custody, "rust_sign_audit_checkpoint", fake_sign)


def _mock_rust_verify(monkeypatch, ok=True, reason="verified"):
    monkeypatch.setenv(p1.VERIFYING_KEY_ENV, _PUBLIC_KEY)
    monkeypatch.setenv(p1.SIGNER_ID_ENV, _SIGNER)
    monkeypatch.setattr(
        p1, "rust_verify_checkpoint_ed25519",
        lambda cp, prev, seq, now: {
            "ok": ok, "reason": reason, "mode": "rust_and_python"})


def test_v2_create_fails_closed_unconfigured(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.delenv("OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID", raising=False)
    with pytest.raises(ValueError, match="signer_not_configured"):
        create_signed_audit_checkpoint_v2(store, "vault")
    # Signer set but Rust custody unconfigured: still no unsigned/v1
    # fallback record is produced.
    monkeypatch.setenv("OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID", _SIGNER)
    for env in (custody.BIN_ENV, custody.SHA_ENV, custody.REQUIRED_ENV,
                custody.AUDIT_CHECKPOINT_KEY_FILE_ENV):
        monkeypatch.delenv(env, raising=False)
    with pytest.raises(ValueError, match="custody_input_malformed"):
        create_signed_audit_checkpoint_v2(store, "vault")


def test_v2_create_and_verify_roundtrip(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setenv("OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID", _SIGNER)
    _mock_custody_sign(monkeypatch)
    signed = create_signed_audit_checkpoint_v2(
        store, "vault", anchored_us=_ANCHORED_US)
    assert signed["schema"] == acs.ED25519_SCHEMA
    assert signed["signer_id"] == _SIGNER
    assert signed["prev_checkpoint_hash"] == acs.GENESIS_PREV_HASH
    assert signed["live_trading_authorized"] is False
    store.append(event("c"))
    _mock_rust_verify(monkeypatch)
    result = verify_audit_checkpoint(store, signed)
    assert result["status"] == "matched"
    assert result["external_anchor_authenticity_verified"] is True
    assert result["current_event_count"] == 3
    assert result["live_trading_authorized"] is False


def test_v2_verify_rejects_tamper_downgrade_and_truncation(
        tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setenv("OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID", _SIGNER)
    _mock_custody_sign(monkeypatch)
    signed = create_signed_audit_checkpoint_v2(
        store, "vault", anchored_us=_ANCHORED_US)
    # Rust verdict rejects (tampered signature/fields): raise, no pass.
    _mock_rust_verify(monkeypatch, ok=False,
                      reason="audit_checkpoint_signature_invalid")
    with pytest.raises(ValueError, match="signature_invalid"):
        verify_audit_checkpoint(store, {**signed, "head_hash": "cd" * 32})
    # Downgrade: stripping the schema yields only the unsigned path,
    # which never claims authenticity.
    unsigned = create_audit_checkpoint(store, "vault")
    result = verify_audit_checkpoint(store, unsigned)
    assert result["external_anchor_authenticity_verified"] is False
    assert unsigned["signed"] is False
    # Unknown schema is rejected outright, never downgraded.
    with pytest.raises(ValueError, match="malformed"):
        verify_audit_checkpoint(
            store, {**signed, "schema": "osiris.audit-checkpoint.v1"})
    # Valid signature but journal truncated after checkpointing:
    # mismatch, authenticity not claimed.
    _mock_rust_verify(monkeypatch)
    with store._connect() as db:
        db.execute("DELETE FROM audit_events WHERE sequence = 1")
    result = verify_audit_checkpoint(store, signed)
    assert result["status"] == "checkpoint_mismatch"
    assert result["external_anchor_authenticity_verified"] is False
    assert "checkpoint_sequence_missing_possible_rollback" in result["issues"]
