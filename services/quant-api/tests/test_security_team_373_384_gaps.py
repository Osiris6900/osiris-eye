"""Team Security gap regressions (#373-#384 subset, paper-only).

Each test pins a fail-closed gap found auditing the merged slices:
crashes on huge ints / mixed-type evidence, incomplete evidence
reported clear, weak/placeholder secrets counted present, identity
casing splits, audit-log injection via reason text, and separation
checks that same-namespace targets could bypass. Internal hardening
only: no issue is closed and no external evidence is claimed.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from osiris_api.feed_quality_gate import FeedObservation, validate_observation
from osiris_api.research_lab import capital, clock, compliance, deploy, iam
from osiris_api.research_lab import quality, secrets
from osiris_api.research_lab.strategy_registry import StrategyRegistry

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import encrypted_backup  # noqa: E402

T = "2026-01-01T00:00:00Z"
DIGEST = "a" * 64


def test_373_session_gate_rejects_negative_and_huge_timestamps():
    assert not iam.session_valid("analyst", issued_at=-100, now=-50)["valid"]
    assert not iam.session_valid("analyst", issued_at=0, now=10**400)["valid"]
    assert iam.session_valid("analyst", issued_at=0, now=10)["valid"]


def test_374_audit_weak_and_placeholder_prefix_secrets_fail_closed():
    out = secrets.audit({"A": "aaaaaaaa", "B": "secret123456",
                         "C": "password123456", "D": "x9!kQ2#mZ8$p"},
                        ["A", "B", "C", "D"])
    assert out["weak"] == ["A"]
    assert set(out["invalid"]) == {"B", "C"}
    assert out["present"] == ["D"] or "D" in out["present"]
    assert out["fail_closed"] is True


def test_377_quality_identity_is_case_insensitive():
    recs = [
        {"id": 1, "source": "Feed", "symbol": "AAPL", "value": 10,
         "event_time": T},
        {"id": 2, "source": "other", "symbol": "aapl", "value": 11,
         "event_time": T},
    ]
    out = quality.score(recs, T)
    assert not out["pass"] and out["conflicts"] == 1


def test_377_feed_gate_rejects_control_char_identity():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    obs = FeedObservation("feed\ninjected", "BTC-USD", now,
                          now + timedelta(seconds=0), 100.0, True, True)
    assert not validate_observation(obs, now=now).accepted


def test_378_clock_huge_ints_and_unbounded_seq_fail_closed():
    assert clock.evaluate(10**400)["orders_fail_closed"] is True
    assert clock.skew_gate(T, T, 10**400)["accepted"] is False
    out = clock.sequence_check([
        {"event_time": T, "seq": 2**63},
        {"event_time": "2026-01-01T00:00:01Z", "seq": 2**63 + 1}])
    assert not out["ordered"]
    out = clock.sequence_check([{"event_time": T, "event_id": "x" * 129}])
    assert not out["ordered"]


def test_379_backup_repeated_byte_key_refused():
    with pytest.raises(encrypted_backup.BackupError):
        encrypted_backup.encrypt_backup(b"data", bytes(32), "x.db")
    with pytest.raises(encrypted_backup.BackupError):
        encrypted_backup._decode_key_material("00" * 32)


def test_381_registry_zero_digest_reason_injection_and_get():
    reg = StrategyRegistry()
    with pytest.raises(ValueError):
        reg.register("s", "v1", artifact_sha256="0" * 64,
                     registered_by="alice", at=T)
    reg.register("s", "v1", artifact_sha256=DIGEST,
                 registered_by="alice", at=T)
    out = reg.transition("s", "v1", "backtest", actor="alice", at=T,
                         reason="ok\ninjected log line")
    assert out["audit_entry"]["detail"]["reason_text"] is None
    assert reg.get(["unhashable"], "v1") is None
    assert StrategyRegistry.verify_audit(reg.audit_log())["valid"]


def test_382_aggregate_exposure_duplicate_stripped_keys_invalid():
    out = capital.aggregate_exposure({"A": 10, " A ": 10}, 100)
    assert out["within_limit"] is False
    assert out["reason"] == "invalid_input"


def test_383_compliance_mixed_keys_and_incomplete_fill_never_clear():
    out = compliance.review([{1: "a", "type": "submit", "ts": 1}],
                            jurisdiction="IN")
    assert out["evidence_sha256"]
    out = compliance.review(
        [{"type": "fill", "side": "buy", "ts": 1},
         {"type": "fill", "side": "sell", "ts": 2}], jurisdiction="IN")
    assert out["determination"] == "review_required"
    assert "incomplete_fill_evidence" in out["flags"]


def test_384_deploy_gate_huge_version_denies_not_crashes():
    out = deploy.gate("1.0", "9" * 5000 + ".0", pinned=True,
                      rollback_available=True, environment="staging",
                      kill_switch_armed=True)
    assert out["allow"] is False


def test_380_seeded_mutation_sweep_never_crashes_or_clears():
    # Deterministic property sweep over the audited parsers (#380):
    # mutated evidence must always produce a verdict, never raise,
    # and never authorize live trading.
    import random
    rng = random.Random(373384)
    atoms = [None, True, 0, -1, 10**400, float("nan"), float("inf"),
             "", "x", [], {}, {"type": "fill", "ts": 1}]
    for _ in range(300):
        events = [rng.choice(atoms) for _ in range(rng.randrange(0, 5))]
        out = compliance.review(events, jurisdiction=rng.choice(
            [None, "IN", "XX", 7]))
        assert out["live_trading_authorized"] is False
        assert clock.evaluate(rng.choice(atoms))["live_trading_authorized"] \
            is False
