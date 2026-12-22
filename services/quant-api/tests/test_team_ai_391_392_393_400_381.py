"""Team AI hardening: #391 wiring, #392 lineage, #393 quarantine release,
#400 experiment seal, #381 registry atomicity. Paper-only throughout;
no reviewer/dataset acceptance is fabricated by any of these paths."""
import copy
import hashlib
import json
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.control_plane.database import Database
from osiris_api.control_plane.drift import ModelDriftMonitor
from osiris_api.control_plane.features import FeatureStore
from osiris_api.control_plane.models import ModelService
from osiris_api.research_lab import lineage
from osiris_api.research_lab.registry import ExperimentRegistry
from osiris_api.research_lab.router import router as research_router
from osiris_api.research_lab.strategy_registry import StrategyRegistry

ART, BT, SH = "a" * 64, "c" * 64, "d" * 64
T = "2026-12-22T01:00:00Z"
EARLY = "2026-12-22T00:00:00Z"
TOKENS = {"viewer": "fixture-viewer-token", "analyst": "fixture-analyst-token"}


def _client(monkeypatch):
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(TOKENS))
    app = FastAPI()
    app.include_router(research_router)
    return TestClient(app)


def _auth(role):
    return {"Authorization": f"Bearer {TOKENS[role]}"}


def _signal(strategy_id, direction="buy"):
    return {"strategy_id": strategy_id, "model_id": "ridge-v1",
            "provenance": f"research:{strategy_id}", "direction": direction,
            "confidence": "1", "weight": "1", "issued_ms": 1000,
            "horizon_ms": 5000, "expires_ms": 6000, "priority": 5}


# --- #391: resolver reachable only behind RBAC, idempotent + audited -----
def test_signal_conflict_route_gated_idempotent_and_refuses_conflict(monkeypatch):
    client = _client(monkeypatch)
    decision_id = f"dec-{uuid.uuid4().hex[:12]}"
    request = {"instrument": "AAPL", "as_of_ms": 2000,
               "decision_id": decision_id,
               "signals": [_signal("alpha"), _signal("beta")]}
    path = "/research-lab/gated/signals/resolve-conflict"
    assert client.post(path, json={"request": request}).status_code == 401
    assert client.post(path, json={"request": request},
                       headers=_auth("viewer")).status_code == 403
    first = client.post(path, json={"request": request}, headers=_auth("analyst"))
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["decision"]["resolution"] == "buy"
    assert body["decision"]["live_execution_authorized"] is False
    assert body["replayed"] is False
    replay = client.post(path, json={"request": request}, headers=_auth("analyst"))
    assert replay.json()["replayed"] is True
    assert replay.json()["audit_sequence"] == body["audit_sequence"]
    conflict = copy.deepcopy(request)
    conflict["signals"][0]["direction"] = "sell"
    refused = client.post(path, json={"request": conflict},
                          headers=_auth("analyst")).json()
    assert refused["decision"]["resolution_outcome"] == "refused"
    verify = client.post(path + "/verify", json={}, headers=_auth("analyst"))
    assert verify.json()["valid"] is True


# --- #381: regressed timestamp mutates nothing; truncation detectable ----
def test_strategy_registry_timestamp_regression_is_atomic():
    reg = StrategyRegistry()
    reg.register("strat", "v1", artifact_sha256=ART, registered_by="alice", at=T)
    with pytest.raises(ValueError, match="timestamp_regression"):
        reg.transition("strat", "v1", "backtest", actor="alice", at=EARLY)
    assert reg.get("strat", "v1")["state"] == "draft"  # not silently moved
    with pytest.raises(ValueError, match="timestamp_regression"):
        reg.register("strat", "v2", artifact_sha256=ART,
                     registered_by="alice", at=EARLY)
    assert reg.get("strat", "v2") is None  # not silently registered
    assert len(reg.audit_log()) == 1


def test_strategy_audit_truncation_detected_against_head():
    reg = StrategyRegistry()
    reg.register("strat", "v1", artifact_sha256=ART, registered_by="alice", at=T)
    reg.transition("strat", "v1", "backtest", actor="alice", at=T)
    log = reg.audit_log()
    head = StrategyRegistry.verify_audit(log)["head_hash"]
    assert StrategyRegistry.verify_audit(log, expected_head_hash=head)["valid"]
    truncated = StrategyRegistry.verify_audit(log[:-1], expected_head_hash=head)
    assert not truncated["valid"] and truncated["reason"] == "head_hash_mismatch"


def test_strategy_registry_route_gated_lifecycle_and_rollback(monkeypatch):
    client = _client(monkeypatch)
    sid = f"strat-{uuid.uuid4().hex[:8]}"
    base = "/research-lab/gated/strategy"
    assert client.post(base + "/register", json={}).status_code == 401
    reg = client.post(base + "/register", headers=_auth("analyst"), json={
        "strategy_id": sid, "version": "v1", "artifact_sha256": ART,
        "registered_by": "alice", "at": T})
    assert reg.status_code == 200, reg.text
    for target, extra in (("backtest", {}),
                          ("shadow", {"backtest_evidence_sha256": BT}),
                          ("paper", {"backtest_evidence_sha256": BT,
                                     "shadow_evidence_sha256": SH,
                                     "risk_approved": True,
                                     "approved_by": "risk_officer"})):
        out = client.post(base + "/transition", headers=_auth("analyst"), json={
            "strategy_id": sid, "version": "v1", "target": target,
            "actor": "alice", "at": T, **extra})
        assert out.json()["allowed"], out.text
    got = client.post(base + "/get", headers=_auth("analyst"),
                      json={"strategy_id": sid, "version": "v1"})
    assert got.json()["state"] == "paper"
    assert got.json()["live_trading_authorized"] is False
    live = client.post(base + "/transition", headers=_auth("analyst"), json={
        "strategy_id": sid, "version": "v1", "target": "live",
        "actor": "alice", "at": T})
    assert not live.json()["allowed"]


# --- #392: lineage chain is strict-canonical, head-bound ------------------
def _records(**extra):
    return {stage: {"id": f"{stage}-1", "timestamp": "2026-12-22T00:00:00Z",
                    **extra}
            for stage in lineage.LINEAGE_STAGES}


def test_lineage_chain_rejects_non_canonical_records():
    with pytest.raises(ValueError):
        lineage.build_chain(_records(x=float("nan")))
    with pytest.raises(ValueError):
        lineage.build_chain(_records(x=(1, 2)))  # tuple != list
    built = lineage.build_chain(_records())
    assert lineage.verify_chain(built["chain"],
                                expected_head_hash=built["head_hash"])["pass"]
    assert not lineage.verify_chain(built["chain"],
                                    expected_head_hash="0" * 64)["pass"]
    extra = copy.deepcopy(built["chain"])
    extra[0]["smuggled"] = True
    assert not lineage.verify_chain(extra)["pass"]


# --- #400: metrics tamper detected; failed migration mutates nothing -----
def test_experiment_registry_seals_metrics():
    reg = ExperimentRegistry()
    out = reg.record({"lr": 0.1}, {"sharpe": 1.5})
    assert reg.get(out["experiment_id"])["metrics"] == {"sharpe": 1.5}
    reg.store[out["experiment_id"]]["metrics"]["sharpe"] = 99.0
    with pytest.raises(ValueError, match="experiment_record_tampered"):
        reg.get(out["experiment_id"])


def test_experiment_legacy_migration_conflict_leaves_store_unchanged():
    reg = ExperimentRegistry()
    cfg = {"lr": 0.2}
    from osiris_api.research_lab.registry import experiment_id_for
    legacy_id = experiment_id_for(cfg)[:16]
    reg.store[legacy_id] = {"config": cfg, "metrics": {"m": 1},
                            "recorded_at": 1.0}
    with pytest.raises(ValueError, match="immutable"):
        reg.record(cfg, {"m": 2})
    assert legacy_id in reg.store  # not migrated by the failed attempt
    out = reg.record(cfg, {"m": 1})
    assert out["already_recorded"] and legacy_id not in reg.store
    assert reg.get(out["experiment_id"])["metrics"] == {"m": 1}


# --- #393: quarantine release needs later clean report + reviewer --------
def _snapshot(store, snapshot_id, values, start_ms):
    joins = []
    for index, value in enumerate(values):
        stamp = start_ms + index
        store.put("value", "BTC", stamp, stamp, float(value),
                  hashlib.sha256(f"{snapshot_id}:{stamp}".encode()).hexdigest())
        joins.append({"entity": "BTC", "as_of_ms": stamp})
    return store.create_snapshot(
        snapshot_id, "alice", {"feature_names": ["value"], "joins": joins})["snapshot"]


def _drift_request(candidate, evaluation_as_of_ms):
    return {"model_id": "model-a", "baseline_snapshot_id": "baseline-a",
            "candidate_snapshot_id": candidate["snapshot_id"],
            "candidate_labels": [
                {"available_ms": row["as_of_ms"] + 1,
                 "value": 2 * row["values"][0]} for row in candidate["rows"]],
            "evaluation_as_of_ms": evaluation_as_of_ms}


def test_quarantine_release_flow(tmp_path):
    db = Database(str(tmp_path / "drift.db"))
    store = FeatureStore(db)
    rows = [{"event_ms": i + 1, "available_ms": i + 1,
             "label_available_ms": i + 1, "features": [float(i)],
             "target": float(2 * i)} for i in range(12)]
    ModelService(db).train("model-a", rows, feature_names=["value"])
    monitor = ModelDriftMonitor(db)
    _snapshot(store, "baseline-a", range(8), 100)
    drifted = _snapshot(store, "candidate-drift", [0, 0, 0, 0, 11, 11, 11, 11], 300)
    report = monitor.evaluate("report-drift", "alice",
                              _drift_request(drifted, 1000))["report"]
    assert report["quarantined"] is True
    with pytest.raises(ValueError, match="model_quarantined"):
        ModelService(db).predict("model-a", [3.0])

    payload = {"model_id": "model-a", "clean_report_id": "report-drift",
               "reviewer_id": "reviewer-1", "reason": "remediated",
               "released_at_ms": 2000}
    # The drift report itself is not clean evidence.
    with pytest.raises(ValueError, match="not_clean"):
        monitor.release_quarantine("release-1", "alice", payload)
    # Later clean re-evaluation (same distribution as baseline).
    clean = _snapshot(store, "candidate-clean", range(8), 400)
    clean_report = monitor.evaluate("report-clean", "alice",
                                    _drift_request(clean, 1500))["report"]
    assert not any(a["severity"] == "critical" for a in clean_report["alerts"])
    payload["clean_report_id"] = "report-clean"
    # Reviewer must differ from actor and from the clean report's actor.
    with pytest.raises(ValueError, match="separation_of_duties"):
        monitor.release_quarantine("release-1", "reviewer-1", payload)
    with pytest.raises(ValueError, match="separation_of_duties"):
        monitor.release_quarantine(
            "release-1", "bob", {**payload, "reviewer_id": "alice"})
    out = monitor.release_quarantine("release-1", "bob", payload)
    assert out["replayed"] is False
    assert out["release"]["live_execution"] is False
    assert out["release"]["independent_review_required"] is True
    assert monitor.quarantine("model-a") is None
    assert ModelService(db).predict("model-a", [3.0]) == pytest.approx(6.0)
    # Idempotent replay; conflicting reuse and double-release refused.
    assert monitor.release_quarantine("release-1", "bob", payload)["replayed"]
    with pytest.raises(ValueError, match="release_id_conflict"):
        monitor.release_quarantine("release-1", "bob",
                                   {**payload, "reason": "other"})
    with pytest.raises(ValueError, match="model_not_quarantined"):
        monitor.release_quarantine("release-2", "bob", payload)
