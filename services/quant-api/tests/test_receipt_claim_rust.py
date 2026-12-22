"""Rust receipt-claim verifier wiring: digest-pinned, fail closed.

The fake verifier stands in for the Rust binary's verdict shape; the
real material validation (tamper/replay/status/freshness) is covered by
the Rust unit tests in services/p2p-node/src/receipt_claim.rs. Here we
prove Python proposes the bound material, refuses on any non-verified
verdict, and takes no SQLite claim when Rust says no.
"""
import hashlib
import sqlite3
import stat

import pytest

from osiris_api.receipt_claim_rust import (
    build_receipt_claim_material,
    receipt_claim_digest,
    receipt_claim_verifier_status,
    rust_verify_receipt_claim,
)
from osiris_api.receipt_intent_trace import claim_receipt_paper_order

EVENT = {
    "event_id": "event-1",
    "message_id": "msg-1",
    "sender_peer_id": "peer-sender",
    "recipient_peer_id": "peer-recipient",
    "envelope_sha256": "a" * 64,
    "accepted_at": 1000,
}
FINGERPRINT = "b" * 64


def _material(**overrides):
    material = build_receipt_claim_material(
        event=EVENT, trace_id="receipt-paper-abc", fingerprint=FINGERPRINT,
        strategy_id="strategy-1", observation_key="provider:BTC:0123",
        side="BUY", quantity="1.5", price="100.25", fee="0",
        intent_status="PAPER_INTENT_APPROVED", now=1100, max_age_seconds=300)
    material.update(overrides)
    return material


def _fake_verifier(tmp_path, verdict, code=0):
    script = tmp_path / "receipt-claim-verify"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "sys.stdin.read()\n"
        f"print(json.dumps({verdict!r}))\n"
        f"sys.exit({code})\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _configure(monkeypatch, script, sha=None):
    monkeypatch.setenv("OSIRIS_RECEIPT_CLAIM_VERIFIER_BIN", str(script))
    monkeypatch.setenv(
        "OSIRIS_RECEIPT_CLAIM_VERIFIER_SHA256",
        sha or hashlib.sha256(script.read_bytes()).hexdigest())


def _clear(monkeypatch):
    for name in ("OSIRIS_RECEIPT_CLAIM_VERIFIER_BIN",
                 "OSIRIS_RECEIPT_CLAIM_VERIFIER_SHA256",
                 "OSIRIS_RECEIPT_CLAIM_VERIFIER_REQUIRED"):
        monkeypatch.delenv(name, raising=False)


def test_unconfigured_is_python_only_unless_required(monkeypatch):
    _clear(monkeypatch)
    assert receipt_claim_verifier_status()["mode"] == "python_only"
    assert receipt_claim_verifier_status()["live_trading_authorized"] is False
    assert rust_verify_receipt_claim(_material()) == (
        True, "rust_receipt_claim_verifier_not_configured")
    monkeypatch.setenv("OSIRIS_RECEIPT_CLAIM_VERIFIER_REQUIRED", "1")
    assert rust_verify_receipt_claim(_material()) == (
        False, "rust_receipt_claim_verifier_unavailable")


def test_digest_binds_every_material_field():
    material = _material()
    assert material["claim_digest"] == receipt_claim_digest(material)
    for field, value in [("quantity", "2"), ("side", "SELL"),
                         ("recipient_peer_id", "peer-other"),
                         ("fingerprint", "c" * 64), ("now", 1050)]:
        tampered = {**material, field: value}
        assert receipt_claim_digest(tampered) != material["claim_digest"]


def test_agreeing_verdict_passes_and_rejection_fails_closed(tmp_path, monkeypatch):
    ok = {"schema": "osiris.receipt-claim-verify.v1", "verified": True,
          "decision": "new", "reason": "ok", "live_trading_authorized": False}
    _configure(monkeypatch, _fake_verifier(tmp_path, ok))
    assert rust_verify_receipt_claim(_material()) == (True, "rust_verified")

    tampered = {**ok, "verified": False, "decision": "rejected",
                "reason": "receipt_claim_tampered"}
    _configure(monkeypatch, _fake_verifier(tmp_path, tampered, code=2))
    assert rust_verify_receipt_claim(_material()) == (
        False, "receipt_claim_tampered")


def test_digest_mismatch_malformed_and_missing_material_fail_closed(
        tmp_path, monkeypatch):
    ok = {"schema": "osiris.receipt-claim-verify.v1", "verified": True,
          "decision": "new", "reason": "ok", "live_trading_authorized": False}
    script = _fake_verifier(tmp_path, ok)
    _configure(monkeypatch, script, sha="0" * 64)
    assert rust_verify_receipt_claim(_material())[0] is False
    _configure(monkeypatch, _fake_verifier(tmp_path, {"verified": True}))
    assert rust_verify_receipt_claim(_material()) == (
        False, "rust_receipt_claim_verifier_unavailable")
    _configure(monkeypatch, script)
    assert rust_verify_receipt_claim(None) == (
        False, "receipt_claim_material_required")


def test_claim_takes_no_row_when_rust_rejects(tmp_path, monkeypatch):
    db = tmp_path / "paper.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(db))
    rejected = {"schema": "osiris.receipt-claim-verify.v1", "verified": False,
                "decision": "rejected", "reason": "receipt_order_already_claimed",
                "live_trading_authorized": False}
    _configure(monkeypatch, _fake_verifier(tmp_path, rejected, code=2))
    with pytest.raises(ValueError, match="receipt_order_already_claimed"):
        claim_receipt_paper_order(
            event_id="event-1", trace_id="receipt-paper-abc",
            fingerprint=FINGERPRINT, material=_material())
    assert not db.exists() or sqlite3.connect(db).execute(
        "SELECT name FROM sqlite_master WHERE name='receipt_paper_order_claims'"
    ).fetchone() is None


def test_claim_replay_and_conflict_with_rust_verified(tmp_path, monkeypatch):
    db = tmp_path / "paper.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(db))
    ok = {"schema": "osiris.receipt-claim-verify.v1", "verified": True,
          "decision": "new", "reason": "ok", "live_trading_authorized": False}
    _configure(monkeypatch, _fake_verifier(tmp_path, ok))
    claim_receipt_paper_order(
        event_id="event-1", trace_id="receipt-paper-abc",
        fingerprint=FINGERPRINT, material=_material())
    # Identical replay is a no-op; a different trace for the same
    # receipt conflicts in the atomic SQLite claim.
    claim_receipt_paper_order(
        event_id="event-1", trace_id="receipt-paper-abc",
        fingerprint=FINGERPRINT, material=_material())
    other = _material(paper_order_trace_id="receipt-paper-other")
    other["claim_digest"] = receipt_claim_digest(other)
    with pytest.raises(ValueError, match="receipt_order_already_claimed"):
        claim_receipt_paper_order(
            event_id="event-1", trace_id="receipt-paper-other",
            fingerprint=FINGERPRINT, material=other)


def test_material_mismatch_refused_even_unconfigured(tmp_path, monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "paper.sqlite3"))
    with pytest.raises(ValueError, match="receipt_claim_material_mismatch"):
        claim_receipt_paper_order(
            event_id="event-1", trace_id="receipt-paper-abc",
            fingerprint="c" * 64, material=_material())
