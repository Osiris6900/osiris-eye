"""Team-C AI/research slice gaps (#369/#381/#391/#392/#393/#400).

Reproduced on main before fixing, paper-only throughout:
* walk-forward embargo was silently ignored in expanding mode while
  ``leakage_free_geometry`` still reported True;
* ``is_pinned_version`` accepted mutable compound refs
  (``refs/heads/main``, ``origin/main``, ``v1.x``, ``v1-latest`` ...);
* ``StrategyRegistry.verify_audit`` verified a hand-assembled entry
  with a recomputed (unkeyed) hash despite an action/schema this
  registry never emits;
* lineage hashing crashed on huge ints, accepted unbounded payloads,
  and ``build_chain`` crashed with TypeError on mixed-type stage keys;
* ``experiment_id_for({})`` minted the hash-of-{} ID for a config
  ``record()``/``get()`` refuse.
"""
import copy

import pytest

from osiris_api.research_lab import lifecycle, lineage, registry, walk_forward
from osiris_api.research_lab.strategy_registry import (
    StrategyRegistry, _entry_hash)

ART = "a" * 64
T = "2026-12-24T17:53:00+00:00"


# --- walk-forward embargo ---------------------------------------------------

def test_expanding_embargo_rejected_not_silently_ignored():
    with pytest.raises(ValueError, match="embargo"):
        walk_forward.plan_walk_forward(
            200, train_size=40, test_size=10, embargo=20, mode="expanding")
    # Default mode is expanding: same fail-closed behaviour.
    with pytest.raises(ValueError, match="embargo"):
        walk_forward.plan_walk_forward(
            200, train_size=40, test_size=10, embargo=1)


def test_rolling_embargo_still_honoured_and_leakage_free():
    out = walk_forward.plan_walk_forward(
        200, train_size=40, test_size=10, embargo=20, mode="rolling")
    assert out["leakage_free_geometry"] is True
    assert out["leakage_violations"] == []
    for prev, fold in zip(out["folds"], out["folds"][1:]):
        assert fold["train_start"] >= prev["test_end"] + 20
    assert out["live_trading_authorized"] is False
    assert out["paper_only"] is True


def test_expanding_without_embargo_unchanged():
    out = walk_forward.plan_walk_forward(100, train_size=40, test_size=10)
    assert out["fold_count"] == 6
    assert out["leakage_free_geometry"] is True


# --- pinned version mutable refs ---------------------------------------------

@pytest.mark.parametrize("version", [
    "refs/heads/main", "origin/main", "heads/main", "release/latest",
    "tags/latest", "current/v2", "latest-1", "v1-latest", "v1.x",
    "1.2.X", "x", "v1/", "v1//v2", "v1.", "v1-", "v1+", "v1.-2",
    "refs/remotes/origin/v1",
])
def test_mutable_compound_refs_not_pinned(version):
    assert lifecycle.is_pinned_version(version) is False
    out = lifecycle.transition(
        "backtest", "shadow", backtest_passed=True, version=version)
    assert not out["allowed"] and out["reason"] == "version_not_pinned"
    assert out["audit_entry"]["version"] is None


@pytest.mark.parametrize("version", [
    "v1", "v2", "1.2.3", "1.2.3+build.4", "mainline",
    "release/v1.2.3", "refs/tags/v1.2.3",
])
def test_pinned_labels_still_pinned(version):
    assert lifecycle.is_pinned_version(version) is True


# --- registry audit schema ----------------------------------------------------

def _genuine_log():
    reg = StrategyRegistry()
    reg.register("strat", "v1", artifact_sha256=ART,
                 registered_by="alice", at=T)
    reg.transition("strat", "v1", "live", actor="alice", at=T)
    reg.transition("strat", "v1", "bogus\ntarget" + "x" * 500,
                   actor="alice", at=T)
    return reg.audit_log()


def _reseal(entry):
    entry = copy.deepcopy(entry)
    entry.pop("entry_hash", None)
    entry["entry_hash"] = _entry_hash(entry)
    return entry


def test_genuine_audit_log_still_verifies():
    log = _genuine_log()
    # Raw caller target is never echoed into the audit detail.
    assert log[2]["detail"]["to_state"] is None
    assert log[1]["detail"]["to_state"] == "live"
    verdict = StrategyRegistry.verify_audit(log)
    assert verdict["valid"] is True
    assert verdict["live_trading_authorized"] is False


@pytest.mark.parametrize("mutate", [
    lambda e: e.update(action="live_trade"),
    lambda e: e.update(strategy_id="bad\nid"),
    lambda e: e.update(version="latest"),
    lambda e: e.update(version="refs/heads/main"),
    lambda e: e.update(actor="x" * 9999),
    lambda e: e.update(reason="ok\ninjected"),
    lambda e: e.update(reason=""),
    lambda e: e.update(detail="not-a-dict"),
    lambda e: e.update(detail={"artifact_sha256": "not-a-digest"}),
    lambda e: e.update(detail={"surprise": True}),
    lambda e: e.update(extra="field"),
    lambda e: e.pop("actor"),
    lambda e: e.update(prev_hash="zz" * 32),
    lambda e: e.update(at="2026-01-01T00:00:00+00:00" + "0" * 100),
])
def test_forged_schema_audit_entry_rejected_despite_reseal(mutate):
    entry = _genuine_log()[0]
    mutate(entry)
    forged = _reseal(entry)
    verdict = StrategyRegistry.verify_audit([forged])
    assert verdict["valid"] is False
    assert verdict["live_trading_authorized"] is False


def test_forged_transition_detail_rejected_despite_reseal():
    entry = _genuine_log()[1]
    entry["detail"] = {"from_state": "draft", "to_state": "live\nx"}
    assert StrategyRegistry.verify_audit(
        [_genuine_log()[0], _reseal(entry)])["valid"] is False


# --- lineage huge-int / size --------------------------------------------------

def test_lineage_huge_int_rejected_cleanly():
    with pytest.raises(ValueError, match="integer too large"):
        lineage.feature_hash("f", {"x": 10 ** 5000}, "t")


def test_lineage_oversized_payloads_rejected():
    with pytest.raises(ValueError):
        lineage.feature_hash("f", {"x": "a" * 100_000}, "t")
    with pytest.raises(ValueError):
        lineage.feature_hash("n" * 600, {"x": 1}, "t")
    with pytest.raises(ValueError):
        lineage.feature_hash("f", {"x": 1}, "t" * 600)
    with pytest.raises(ValueError):
        lineage.feature_hash("f", {f"k{i}": i for i in range(20_000)}, "t")
    # Many individually-legal strings still bounded in total.
    with pytest.raises(ValueError, match="262144"):
        lineage.feature_hash(
            "f", {f"k{i}": "a" * 1000 for i in range(1000)}, "t")


def test_lineage_normal_hash_unchanged_shape():
    digest = lineage.feature_hash("f", {"x": 1}, "log")
    assert len(digest) == 64
    assert digest == lineage.feature_hash("f", {"x": 1}, "log")


def _records(**over):
    base = {stage: {"timestamp": "2026-12-24T00:00:00+00:00",
                    "version": "v1"} for stage in lineage.LINEAGE_STAGES}
    base.update(over)
    return base


def test_build_chain_mixed_type_stage_keys_fail_closed():
    with pytest.raises(ValueError, match="unknown lineage stages"):
        lineage.build_chain({1: {}, "x": {}})


def test_build_chain_oversized_record_rejected_and_verify_fails():
    records = _records()
    records["model"] = {**records["model"], "blob": "a" * 100_000}
    with pytest.raises(ValueError):
        lineage.build_chain(records)
    built = lineage.build_chain(_records())
    assert lineage.verify_chain(built["chain"])["pass"] is True
    tampered = copy.deepcopy(built["chain"])
    tampered[2]["record"]["blob"] = "a" * 100_000
    assert lineage.verify_chain(tampered)["pass"] is False


# --- empty-config experiment ID ------------------------------------------------

def test_empty_config_has_no_experiment_id():
    with pytest.raises(ValueError, match="non-empty"):
        registry.experiment_id_for({})
    with pytest.raises(ValueError):
        registry.ExperimentRegistry().record({}, {"m": 1})


def test_nonempty_config_id_unchanged():
    cfg = {"lr": 0.1, "seed": 7}
    eid = registry.experiment_id_for(cfg)
    assert len(eid) == 64
    reg = registry.ExperimentRegistry()
    out = reg.record(cfg, {"sharpe": 1.2})
    assert out["experiment_id"] == eid
    assert out["live_trading_authorized"] is False
