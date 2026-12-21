"""#381 strategy lifecycle: pinned versions, separation of duties,
immutable registry, evidence-bound promotion, approved rollback and
hash-chained audit log. Paper-only throughout."""
import copy

import pytest

from osiris_api.research_lab import lifecycle
from osiris_api.research_lab.strategy_registry import StrategyRegistry

ART = "a" * 64
ART2 = "b" * 64
BT = "c" * 64
SH = "d" * 64
T = "2026-12-22T00:00:00Z"


def _promote_to_paper(reg, version="v1", actor="alice", approver="risk_officer"):
    reg.register("strat", version, artifact_sha256=ART,
                 registered_by=actor, at=T)
    assert reg.transition("strat", version, "backtest", actor=actor, at=T)["allowed"]
    assert reg.transition("strat", version, "shadow", actor=actor, at=T,
                          backtest_evidence_sha256=BT)["allowed"]
    return reg.transition("strat", version, "paper", actor=actor, at=T,
                          backtest_evidence_sha256=BT,
                          shadow_evidence_sha256=SH, risk_approved=True,
                          approved_by=approver)


# --- lifecycle primitive -------------------------------------------------
@pytest.mark.parametrize("version", ["latest", "main", "HEAD", " v1", "v1 ",
                                     "v1\nadmin", "v*", "", "x" * 129, 1, None])
def test_floating_or_dirty_version_cannot_promote(version):
    out = lifecycle.transition("shadow", "paper", backtest_passed=True,
                               shadow_passed=True, risk_approved=True,
                               approved_by="risk_officer", version=version)
    assert not out["allowed"]
    assert out["audit_entry"]["version"] is None  # never echo raw input


@pytest.mark.parametrize("approver", [" alice", "alice\nroot", "", "x" * 129, 7])
def test_dirty_approver_rejected_and_not_echoed(approver):
    out = lifecycle.transition("shadow", "paper", backtest_passed=True,
                               shadow_passed=True, risk_approved=True,
                               approved_by=approver, version="v1")
    assert not out["allowed"] and out["reason"] == "approval_required"
    assert out["audit_entry"]["approved_by"] is None


def test_self_approval_denied_case_insensitively():
    out = lifecycle.transition("shadow", "paper", backtest_passed=True,
                               shadow_passed=True, risk_approved=True,
                               approved_by="Alice", requested_by="alice",
                               version="v1")
    assert not out["allowed"] and out["reason"] == "separation_of_duties"


def test_unhashable_state_and_target_fail_closed_not_typeerror():
    with pytest.raises(ValueError):
        lifecycle.transition(["draft"], "backtest")
    out = lifecycle.transition("draft", ["backtest"])
    assert not out["allowed"] and out["audit_entry"]["to_state"] is None


def test_pinned_version_still_promotes():
    out = lifecycle.transition("shadow", "paper", backtest_passed=True,
                               shadow_passed=True, risk_approved=True,
                               approved_by="risk_officer", requested_by="alice",
                               version="1.2.3+build.4")
    assert out["allowed"] and out["live_trading_authorized"] is False


# --- registry -------------------------------------------------------------
def test_register_immutable_and_idempotent():
    reg = StrategyRegistry()
    first = reg.register("strat", "v1", artifact_sha256=ART,
                         registered_by="alice", at=T)
    again = reg.register("strat", "v1", artifact_sha256=ART,
                         registered_by="alice", at=T)
    assert not first["already_registered"] and again["already_registered"]
    with pytest.raises(ValueError, match="version_immutable_conflict"):
        reg.register("strat", "v1", artifact_sha256=ART2,
                     registered_by="alice", at=T)
    with pytest.raises(ValueError, match="version_not_pinned"):
        reg.register("strat", "latest", artifact_sha256=ART,
                     registered_by="alice", at=T)
    with pytest.raises(ValueError, match="artifact_digest_invalid"):
        reg.register("strat", "v2", artifact_sha256="not-a-digest",
                     registered_by="alice", at=T)


def test_promotion_requires_evidence_digests_not_booleans():
    reg = StrategyRegistry()
    reg.register("strat", "v1", artifact_sha256=ART, registered_by="alice", at=T)
    reg.transition("strat", "v1", "backtest", actor="alice", at=T)
    assert not reg.transition("strat", "v1", "shadow", actor="alice", at=T)["allowed"]
    assert not reg.transition("strat", "v1", "shadow", actor="alice", at=T,
                              backtest_evidence_sha256="yes")["allowed"]
    assert reg.transition("strat", "v1", "shadow", actor="alice", at=T,
                          backtest_evidence_sha256=BT)["allowed"]
    # No shadow evidence / self-approval cannot reach paper.
    assert not reg.transition("strat", "v1", "paper", actor="alice", at=T,
                              backtest_evidence_sha256=BT, risk_approved=True,
                              approved_by="risk_officer")["allowed"]
    assert not reg.transition("strat", "v1", "paper", actor="alice", at=T,
                              backtest_evidence_sha256=BT,
                              shadow_evidence_sha256=SH, risk_approved=True,
                              approved_by="alice")["allowed"]
    assert reg.get("strat", "v1")["state"] == "shadow"


def test_single_paper_version_and_approved_rollback():
    reg = StrategyRegistry()
    assert _promote_to_paper(reg, "v1")["allowed"]
    # v2 cannot enter paper while v1 is paper.
    reg.register("strat", "v2", artifact_sha256=ART2, registered_by="alice", at=T)
    reg.transition("strat", "v2", "backtest", actor="alice", at=T)
    reg.transition("strat", "v2", "shadow", actor="alice", at=T,
                   backtest_evidence_sha256=BT)
    blocked = reg.transition("strat", "v2", "paper", actor="alice", at=T,
                             backtest_evidence_sha256=BT,
                             shadow_evidence_sha256=SH, risk_approved=True,
                             approved_by="risk_officer")
    assert not blocked["allowed"] and blocked["reason"] == "another_version_in_paper"
    # Rollback to a never-paper version is denied; retire v1, promote v2,
    # then approved rollback to v1 is denied too (retired is terminal).
    assert not reg.rollback("strat", "v2", actor="alice",
                            approved_by="risk_officer", reason="bad",
                            at=T)["allowed"]
    reg.transition("strat", "v1", "shadow", actor="alice", at=T)
    assert reg.transition("strat", "v2", "paper", actor="alice", at=T,
                          backtest_evidence_sha256=BT,
                          shadow_evidence_sha256=SH, risk_approved=True,
                          approved_by="risk_officer")["allowed"]
    assert not reg.rollback("strat", "v1", actor="alice",
                            approved_by="alice", reason="regression",
                            at=T)["allowed"]  # self-approved rollback
    assert not reg.rollback("strat", "v1", actor="alice",
                            approved_by="risk_officer", reason="",
                            at=T)["allowed"]  # no reason
    out = reg.rollback("strat", "v1", actor="alice",
                       approved_by="risk_officer", reason="regression", at=T)
    assert out["allowed"] and out["paper_version"] == "v1"
    assert reg.get("strat", "v2")["state"] == "shadow"
    assert out["live_trading_authorized"] is False


def test_live_unreachable_and_unknown_version_denied():
    reg = StrategyRegistry()
    _promote_to_paper(reg)
    assert not reg.transition("strat", "v1", "live", actor="alice", at=T)["allowed"]
    assert not reg.transition("strat", "nope", "backtest", actor="alice",
                              at=T)["allowed"]


def test_audit_chain_verifies_and_detects_tamper():
    reg = StrategyRegistry()
    _promote_to_paper(reg)
    reg.transition("strat", "v1", "live", actor="alice", at=T)  # denial logged
    log = reg.audit_log()
    assert StrategyRegistry.verify_audit(log)["valid"]
    assert any(not e["allowed"] for e in log)
    tampered = copy.deepcopy(log)
    tampered[1]["actor"] = "mallory"
    assert not StrategyRegistry.verify_audit(tampered)["valid"]
    reordered = copy.deepcopy(log)
    reordered[0], reordered[1] = reordered[1], reordered[0]
    assert not StrategyRegistry.verify_audit(reordered)["valid"]
    truncated = log[:-1]
    head = StrategyRegistry.verify_audit(log)["head_hash"]
    assert StrategyRegistry.verify_audit(truncated)["head_hash"] != head


def test_audit_timestamps_must_be_aware_and_non_decreasing():
    reg = StrategyRegistry()
    with pytest.raises(ValueError, match="timestamp_must_be_aware"):
        reg.register("strat", "v1", artifact_sha256=ART,
                     registered_by="alice", at="2026-12-22T00:00:00")
    reg.register("strat", "v1", artifact_sha256=ART, registered_by="alice",
                 at="2026-12-22T01:00:00Z")
    with pytest.raises(ValueError, match="timestamp_regression"):
        reg.transition("strat", "v1", "backtest", actor="alice", at=T)


def test_registry_snapshots_are_detached():
    reg = StrategyRegistry()
    _promote_to_paper(reg)
    snap = reg.get("strat", "v1")
    snap["state"] = "live"
    assert reg.get("strat", "v1")["state"] == "paper"
