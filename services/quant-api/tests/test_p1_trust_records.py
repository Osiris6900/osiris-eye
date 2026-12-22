"""P1: signed audit checkpoints, ledger single-writer lease, promotion
Rust-verification bridge. Paper-only; synthetic fixtures only."""
import sqlite3
import threading

import pytest

from osiris_api import audit_checkpoint_signing as acs
from osiris_api import p1_rust_bridge as bridge
from osiris_api.paper_ledger_writer_lease import (
    acquire_writer_lease,
    assert_fencing_token,
    assert_no_live_writer_for_restore,
    release_writer_lease,
    renew_writer_lease,
)

SECRET = "p1-test-secret-0123456789abcdef"
NOW_US = 1_800_000_100_000_000


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("OSIRIS_P1_TRUST_SECRET", SECRET)
    monkeypatch.delenv("OSIRIS_P1_RUST_BIN", raising=False)
    monkeypatch.delenv("OSIRIS_P1_RUST_SHA256", raising=False)
    monkeypatch.delenv("OSIRIS_P1_RUST_REQUIRED", raising=False)


def _checkpoint(sequence=41, head="ab" * 32):
    return {"anchor_id": "anchor-1", "sequence": sequence,
            "event_count": sequence + 1, "head_hash": head}


# --- audit checkpoint signing -------------------------------------------

def test_checkpoint_golden_vector_matches_rust():
    signed = acs.sign_checkpoint(
        _checkpoint(), anchored_us=1_800_000_000_000_000)
    assert signed["signature"] == (
        "1e24dc49d2211f840618c07a3d702165e402eb70a540403dc33ab0d142e97f3a")
    assert signed["checkpoint_hash"] == (
        "173262e434e97768a44dfd05bc05111a8cebb0a20d51ee56b2aab5c0b7aa4167")
    assert signed["live_trading_authorized"] is False


def test_checkpoint_chain_and_tamper():
    first = acs.sign_checkpoint(_checkpoint(), anchored_us=NOW_US - 10)
    ok = acs.verify_signed_checkpoint(first, now_us=NOW_US)
    assert ok["status"] == "verified"
    assert ok["verification_mode"] == "python_only"  # honest, not Rust
    second = acs.sign_checkpoint(
        _checkpoint(99, "cd" * 32),
        prev_checkpoint_hash=first["checkpoint_hash"], anchored_us=NOW_US - 5)
    acs.verify_signed_checkpoint(
        second, expected_prev_hash=first["checkpoint_hash"],
        prev_sequence=41, now_us=NOW_US)
    # Tampered head hash.
    evil = dict(second, head_hash="ef" * 32)
    with pytest.raises(ValueError, match="signature_invalid"):
        acs.verify_signed_checkpoint(
            evil, expected_prev_hash=first["checkpoint_hash"],
            prev_sequence=41, now_us=NOW_US)
    # Dropped predecessor: chain link mismatch.
    with pytest.raises(ValueError, match="chain_link_mismatch"):
        acs.verify_signed_checkpoint(second, now_us=NOW_US)
    # Replay: sequence not monotonic.
    with pytest.raises(ValueError, match="sequence_not_monotonic"):
        acs.verify_signed_checkpoint(
            second, expected_prev_hash=first["checkpoint_hash"],
            prev_sequence=99, now_us=NOW_US)
    # Short secret fails closed.
    with pytest.raises(ValueError, match="trust_not_configured"):
        acs.sign_checkpoint(_checkpoint(), secret="short")


def test_checkpoint_rust_required_unconfigured_fails_closed(monkeypatch):
    monkeypatch.setenv("OSIRIS_P1_RUST_REQUIRED", "1")
    signed = acs.sign_checkpoint(_checkpoint(), anchored_us=NOW_US - 10)
    with pytest.raises(ValueError, match="rust_p1_verifier_unavailable"):
        acs.verify_signed_checkpoint(signed, now_us=NOW_US)


# --- promotion approval ---------------------------------------------------

def _approval(**over):
    ap = {"model_id": "ridge-promo", "artifact_sha256": "cd" * 32,
          "author": "model-author", "reviewer": "independent-reviewer",
          "stage": "shadow", "issued_us": 1_800_000_000_000_000,
          "expires_us": 1_800_086_400_000_000}
    ap.update(over)
    return bridge.sign_promotion_approval(ap)


def test_promotion_golden_vector_and_stages():
    signed = _approval()
    assert signed["signature"] == (
        "df94828ccf9fa4719d167f6c60c05f86468b7986d656e9e8f08b6bd610ca7f4a")
    for stage in ("shadow", "canary", "rollback"):
        ok = bridge.verify_promotion_approval(
            _approval(stage=stage),
            expected_artifact_sha256="cd" * 32, now_us=NOW_US)
        assert ok["stage"] == stage
        assert ok["live_deployment_authorized"] is False
        assert ok["live_trading_authorized"] is False
    with pytest.raises(ValueError, match="stage_not_allowed"):
        bridge.verify_promotion_approval(
            _approval(stage="live"),
            expected_artifact_sha256="cd" * 32, now_us=NOW_US)


def test_promotion_self_approval_expiry_hash_binding():
    with pytest.raises(ValueError, match="self_approval"):
        bridge.verify_promotion_approval(
            _approval(reviewer="Model-Author"),
            expected_artifact_sha256="cd" * 32, now_us=NOW_US)
    with pytest.raises(ValueError, match="expired"):
        bridge.verify_promotion_approval(
            _approval(), expected_artifact_sha256="cd" * 32,
            now_us=1_800_086_400_000_000)
    with pytest.raises(ValueError, match="hash_mismatch"):
        bridge.verify_promotion_approval(
            _approval(), expected_artifact_sha256="ef" * 32, now_us=NOW_US)
    tampered = dict(_approval(), reviewer="mallory")
    with pytest.raises(ValueError, match="signature_invalid"):
        bridge.verify_promotion_approval(
            tampered, expected_artifact_sha256="cd" * 32, now_us=NOW_US)


# --- ledger writer lease --------------------------------------------------

def test_concurrent_writers_exactly_one_wins(tmp_path):
    db = str(tmp_path / "ledger.db")
    results, errors = [], []

    def contend(i):
        try:
            results.append(acquire_writer_lease(db, owner_id=f"w{i}"))
        except ValueError as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=contend, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 1
    assert errors == ["paper_ledger_writer_lease_held"] * 7


def test_stale_writer_fenced_and_crash_recovery(tmp_path):
    db = str(tmp_path / "ledger.db")
    first = acquire_writer_lease(db, owner_id="crashed", ttl_seconds=10,
                                 now=1000.0)
    # Live lease blocks takeover and restore.
    with pytest.raises(ValueError, match="lease_held"):
        acquire_writer_lease(db, owner_id="other", now=1005.0)
    with pytest.raises(ValueError, match="restore_refused_live_writer"):
        assert_no_live_writer_for_restore(db, now=1005.0)
    # Crash: lease expires, takeover with a higher fencing token.
    second = acquire_writer_lease(db, owner_id="recovered", ttl_seconds=10,
                                  now=1011.0)
    assert second.fencing_token > first.fencing_token
    # Stale writer is fenced inside its write transaction and cannot
    # renew or release the winner's lease.
    conn = sqlite3.connect(db)
    with pytest.raises(ValueError, match="stale_writer_fenced"):
        assert_fencing_token(conn, first, now=1012.0)
    assert_fencing_token(conn, second, now=1012.0)
    conn.close()
    with pytest.raises(ValueError, match="stale_writer_fenced"):
        renew_writer_lease(db, first, now=1012.0)
    assert release_writer_lease(db, first) is False
    assert release_writer_lease(db, second) is True
    assert_no_live_writer_for_restore(db, now=1012.0)


def test_ledger_fill_under_lease_and_held_lease_refuses(tmp_path, monkeypatch):
    from osiris_api import durable_paper_ledger as ledger

    db = str(tmp_path / "legacy.db")
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", db)
    monkeypatch.delenv("OSIRIS_PAPER_EXECUTION_DB", raising=False)
    resolved = ledger._database()
    assert resolved == db
    ledger.initialize_account("1000")
    fill = ledger.synthetic_fill("k1", "BTC", "BUY", "1", "100")
    assert fill["status"] == "synthetic_fill"
    # Another live writer holding the lease refuses fills fail-closed.
    held = acquire_writer_lease(resolved, owner_id="other-process")
    try:
        with pytest.raises(ValueError, match="lease_held"):
            ledger.synthetic_fill("k2", "BTC", "BUY", "1", "100")
    finally:
        release_writer_lease(resolved, held)
    assert ledger.synthetic_fill("k2", "BTC", "BUY", "1", "100")["status"] \
        == "synthetic_fill"
