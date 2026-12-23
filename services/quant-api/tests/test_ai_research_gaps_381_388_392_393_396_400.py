"""AI-research slice gaps: #381 #388 #392 #393 #396 #400 (paper-only).

Each test pins a previously fail-open / unwired behaviour verified
against main: tampered stores served as valid, performance drift
ignored, overflowing stress reported as no-breach, drafts that could
never complete, stale liquidity scoring "liquid", and one evidence
digest acting as backtest + shadow + artifact.
"""
import sqlite3

import pytest

from osiris_api.experiment_registry_durable import DurableExperimentRegistry
from osiris_api.feature_store_online import OnlineFeatureStore, evaluate_feature_store
from osiris_api.model_drift_monitor import ProductionDriftMonitor, evaluate_drift
from osiris_api.research_lab import liquidity_score
from osiris_api.research_lab.strategy_registry import StrategyRegistry
from osiris_api.stress_testing import stress_portfolio

BASE = [i / 100.0 for i in range(100)]


# --- #392 feature store -------------------------------------------------
def test_feature_definitions_persist_and_tamper_fails_closed(tmp_path):
    path = str(tmp_path / "features.sqlite3")
    store = OnlineFeatureStore(path)
    store.register_feature("momentum", max_staleness_ms=1000, source="research")
    store.put("AAA", "momentum", 1.0, event_time_ms=100, ingestion_time_ms=100)
    reopened = OnlineFeatureStore(path)  # no re-registration needed
    assert reopened.online_latest("AAA", ["momentum"], now_ms=200)[
        "values"]["momentum"]["value"] == 1.0
    with pytest.raises(ValueError):  # persisted definition is immutable
        reopened.register_feature("momentum", max_staleness_ms=5)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE feature_rows SET value = 777")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError):  # edited row != its content hash
        OnlineFeatureStore(path)


def test_feature_conflicting_rewrite_refused_identical_idempotent():
    store = OnlineFeatureStore()
    store.register_feature("f")
    store.put("A", "f", 1.0, event_time_ms=100, ingestion_time_ms=100)
    again = store.put("A", "f", 1.0, event_time_ms=100, ingestion_time_ms=100)
    assert again["value"] == 1.0
    with pytest.raises(ValueError):
        store.put("A", "f", 999.0, event_time_ms=100, ingestion_time_ms=100)
    assert store.get_point_in_time("A", ["f"], as_of_ms=100)[
        "values"]["f"]["value"] == 1.0
    with pytest.raises(ValueError):  # typo'd field must not silently pass
        evaluate_feature_store({
            "definitions": [{"feature": "f"}], "rows": [], "entity": "A",
            "features": ["f"], "as_of_ms": 1, "fail_on_mising": True})


# --- #393 drift ---------------------------------------------------------
def test_drift_performance_decay_escalates_status():
    out = evaluate_drift({"baseline": BASE, "current": list(BASE),
                          "baseline_errors": [0.1] * 10,
                          "current_errors": [100.0] * 10})
    assert out["status"] == "quarantine"
    assert any("mae_ratio" in r for r in out["reasons"])
    zero_base = evaluate_drift({"baseline": BASE, "current": list(BASE),
                                "baseline_errors": [0.0] * 10,
                                "current_errors": [0.5] * 10})
    assert zero_base["status"] == "quarantine"
    assert zero_base["performance_drift"]["mae_ratio_unbounded"] is True
    with pytest.raises(ValueError):  # typo'd thresholds key
        evaluate_drift({"baseline": BASE, "current": BASE,
                        "threshholds": {"psi_warn": 0.001}})


def test_drift_tampered_status_never_serves(tmp_path):
    path = str(tmp_path / "drift.sqlite3")
    monitor = ProductionDriftMonitor(path)
    monitor.register_model("m1")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE drift_models SET status = 'banana'")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError):
        ProductionDriftMonitor(path)
    monitor._models["m1"]["status"] = "banana"  # in-memory tamper too
    assert monitor.serving_gate("m1")["serving_allowed"] is False


# --- #388 stress --------------------------------------------------------
def test_stress_overflow_and_ambiguous_inputs_fail_closed():
    with pytest.raises(ValueError):  # was worst_pnl=inf, breach=False
        stress_portfolio({"positions": {"A": 1e308, "B": 1e308},
                          "scenarios": [{"shocks": {"A": 1.0, "B": 1.0}}],
                          "loss_limit": 1.0})
    with pytest.raises(ValueError):  # both inputs: one silently ignored
        stress_portfolio({"positions": {"A": 100.0},
                          "scenarios": [{"shocks": {"A": -0.5}}],
                          "returns_history": {"A": [0.01] * 20}})
    with pytest.raises(ValueError):  # shock for an unheld asset
        stress_portfolio({"positions": {"A": 100.0},
                          "scenarios": [{"shocks": {"A": -0.1, "ZZZ": -0.9}}]})
    with pytest.raises(ValueError):  # duplicate names hide the worst
        stress_portfolio({"positions": {"A": 100.0}, "scenarios": [
            {"name": "x", "shocks": {"A": -0.1}},
            {"name": "x", "shocks": {"A": -0.9}}]})
    with pytest.raises(ValueError):  # trimmed-key collision
        stress_portfolio({"positions": {" A": 1.0, "A": 2.0},
                          "scenarios": [{"shocks": {"A": -0.1}}]})


# --- #400 experiment registry -------------------------------------------
RECORD = {"experiment_id": "e1", "name": "n", "params": {"lookback": 20},
          "dataset_descriptor": {"source": "fixture"}, "code_version": "v1",
          "seed": 42, "metrics": {}, "status": "draft"}


def test_experiment_draft_can_complete_but_terminal_is_immutable(tmp_path):
    registry = DurableExperimentRegistry(str(tmp_path / "exp.sqlite3"))
    registry.register(RECORD)
    registry.transition_status("e1", "running")
    done = registry.transition_status("e1", "completed",
                                      metrics={"sharpe": 1.25})
    assert done["status"] == "completed"
    assert done["previous_status"] == "running"
    reopened = DurableExperimentRegistry(str(tmp_path / "exp.sqlite3"))
    assert reopened.get("e1")["metrics"] == {"sharpe": 1.25}
    with pytest.raises(ValueError):  # terminal: no way back
        reopened.transition_status("e1", "running")
    with pytest.raises(ValueError):  # identity fields stay immutable
        reopened.register({**RECORD, "status": "completed",
                           "metrics": {"sharpe": 9.9}})


def test_experiment_strict_fields_and_rerun():
    registry = DurableExperimentRegistry(":memory:")
    with pytest.raises(ValueError):  # typo'd metrics key
        registry.register({**RECORD, "metric": {"a": 1}})
    with pytest.raises(ValueError):  # [] is not {}
        registry.register({**RECORD, "metrics": []})
    with pytest.raises(ValueError):  # fingerprint vs descriptor disagree
        registry.register({**RECORD, "dataset_fingerprint": "0" * 64})
    registry.register({**RECORD, "status": "completed",
                       "metrics": {"sharpe": 1.0}})
    rerun = {"params": {"lookback": 20},
             "dataset_descriptor": {"source": "fixture"},
             "code_version": "v1", "seed": 42,
             "metrics": {"sharpe": 1.0, "extra": 999.0}}
    out = registry.verify_reproducibility("e1", rerun)
    assert out["reproducible"] is False
    assert any("extra" in m for m in out["mismatches"])


# --- #396 liquidity staleness -------------------------------------------
def _obs(ts=None):
    rows = [{"traded_value": 1e7, "absolute_return": 0.01, "spread_bps": 1.0,
             "displayed_depth_value": 1e7} for _ in range(10)]
    if ts is not None:
        for row in rows:
            row["observed_at_ms"] = ts
    return rows


def test_liquidity_stale_gate():
    untimed = liquidity_score.evaluate_liquidity(_obs(), order_value=1000.0)
    assert untimed["stale_data_gate_evaluated"] is False
    assert untimed["licensed"] is False
    fresh = liquidity_score.evaluate_liquidity(
        _obs(9_000), order_value=1000.0, as_of_ms=10_000, max_age_ms=5_000)
    assert fresh["stale_data_gate_evaluated"] is True
    assert fresh["newest_observation_age_ms"] == 1000
    with pytest.raises(ValueError):  # stale book must not score liquid
        liquidity_score.evaluate_liquidity(
            _obs(0), order_value=1000.0, as_of_ms=10_000, max_age_ms=5_000)
    with pytest.raises(ValueError):  # future-dated observation
        liquidity_score.evaluate_liquidity(
            _obs(20_000), order_value=1000.0, as_of_ms=10_000,
            max_age_ms=5_000)
    with pytest.raises(ValueError):  # gate needs timestamps on every row
        liquidity_score.evaluate_liquidity(
            _obs(), order_value=1000.0, as_of_ms=10_000, max_age_ms=5_000)


# --- #381 evidence distinctness -----------------------------------------
def test_strategy_evidence_digest_cannot_be_reused():
    registry = StrategyRegistry()
    artifact, backtest, shadow = "a" * 64, "b" * 64, "c" * 64
    at = "2026-12-23T00:00:00+00:00"
    registry.register("s1", "v1.0.0", artifact_sha256=artifact,
                      registered_by="alice", at=at)
    registry.transition("s1", "v1.0.0", "backtest", actor="alice", at=at)
    denied = registry.transition(
        "s1", "v1.0.0", "shadow", actor="alice", at=at,
        backtest_evidence_sha256=artifact)  # artifact as its own evidence
    assert denied["allowed"] is False
    assert denied["reason"] == "evidence_digest_reused"
    ok = registry.transition("s1", "v1.0.0", "shadow", actor="alice", at=at,
                             backtest_evidence_sha256=backtest)
    assert ok["allowed"] is True
    denied = registry.transition(
        "s1", "v1.0.0", "paper", actor="alice", at=at,
        backtest_evidence_sha256=backtest,
        shadow_evidence_sha256=backtest,  # same digest, two hats
        risk_approved=True, approved_by="bob")
    assert denied["allowed"] is False
    assert denied["reason"] == "evidence_digest_reused"
    ok = registry.transition(
        "s1", "v1.0.0", "paper", actor="alice", at=at,
        backtest_evidence_sha256=backtest, shadow_evidence_sha256=shadow,
        risk_approved=True, approved_by="bob")
    assert ok["allowed"] is True
    assert ok["live_trading_authorized"] is False
