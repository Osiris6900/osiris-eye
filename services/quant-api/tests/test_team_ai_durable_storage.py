"""Team AI durable-storage production integration.

Covers #400/#399/#397/#396/#395/#394/#393/#392/#391/#389/#388
(#386 calendar already has its own durable store): stateful
research-lab primitives and stateless run records must survive a
process restart when OSIRIS_RESEARCH_LAB_DB_PATH is configured,
tampering must fail closed, and a production-like environment
without the path must refuse stateful routes instead of silently
keeping audit/idempotency state in memory. Paper-only throughout;
no external reviewer/licence/host acceptance is claimed.
"""
import json
import sqlite3
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.research_lab import router as router_module
from osiris_api.research_lab.durable_store import (
    DurableExperimentRegistry, DurableReplayGuard,
    DurableResearchStore, DurableSignalLedger,
    DurableStrategyRegistry)

TOKENS = {"viewer": "fixture-viewer-token",
          "analyst": "fixture-analyst-token"}
ART = "a" * 64
T = "2026-12-22T01:00:00Z"


def _store(tmp_path):
    return DurableResearchStore(str(tmp_path / "research-lab.sqlite3"))


def _signal(strategy_id):
    return {"strategy_id": strategy_id, "model_id": "ridge-v1",
            "provenance": f"research:{strategy_id}", "direction": "buy",
            "confidence": "1", "weight": "1", "issued_ms": 1000,
            "horizon_ms": 5000, "expires_ms": 6000, "priority": 5}


def _request(decision_id):
    return {"instrument": "AAPL", "as_of_ms": 2000,
            "decision_id": decision_id,
            "signals": [_signal("alpha"), _signal("beta")]}


# --- store primitives -----------------------------------------------------

def test_store_chain_idempotent_unique_and_conflict(tmp_path):
    store = _store(tmp_path)
    first = store.append("ns", "k1", {"v": 1}, unique_key=True)
    again = store.append("ns", "k1", {"v": 1}, unique_key=True)
    assert again["already_recorded"] is True
    assert again["entry_hash"] == first["entry_hash"]
    with pytest.raises(ValueError, match="durable_record_key_conflict"):
        store.append("ns", "k1", {"v": 2}, unique_key=True)
    verdict = store.verify()
    assert verdict["valid"] and verdict["entries"] == 1
    assert verdict["live_trading_authorized"] is False


def test_store_tamper_fails_closed(tmp_path):
    path = str(tmp_path / "research-lab.sqlite3")
    store = DurableResearchStore(path)
    store.append("ns", "k1", {"v": 1}, unique_key=True)
    db = sqlite3.connect(path)
    db.execute("UPDATE research_lab_events SET payload_json=?",
               (json.dumps({"v": 999}),))
    db.commit()
    db.close()
    with pytest.raises(ValueError, match="durable_store_tampered"):
        DurableResearchStore(path).load("ns")


def test_store_rejects_noncanonical_stored_payloads(tmp_path):
    # A row whose hash chain is internally consistent but whose stored
    # payload_json is not the canonical form append() would have written
    # (duplicate keys, reordered/spaced keys, NaN, oversize) is tamper:
    # two stored texts must never load as one payload, and verify() must
    # not bless a payload append() would have refused.
    import hashlib

    genesis = "0" * 64
    cases = [
        ("ns", "k", '{"v":1,"v":2}'),
        ("ns", "k", '{"b":1, "a":2}'),
        ("ns", "k", '{"v":NaN}'),
        ("ns", "k", '{"v":"' + "x" * (1024 * 1024) + '"}'),
        ("a\x00b", "c", '{"v":1}'),
    ]
    for index, (namespace, key, payload_json) in enumerate(cases):
        path = str(tmp_path / f"crafted-{index}.sqlite3")
        DurableResearchStore(path)
        digest = hashlib.sha256(
            "\x00".join((genesis, namespace, key, payload_json)).encode()
        ).hexdigest()
        db = sqlite3.connect(path)
        db.execute(
            "INSERT INTO research_lab_events"
            " (namespace, record_key, payload_json, prev_hash, entry_hash)"
            " VALUES (?, ?, ?, ?, ?)",
            (namespace, key, payload_json, genesis, digest))
        db.commit()
        db.close()
        with pytest.raises(ValueError, match="durable_store_tampered"):
            DurableResearchStore(path).verify()
        with pytest.raises(ValueError, match="durable_store_tampered"):
            DurableResearchStore(path).load(namespace)


def test_store_rejects_unconfigured_and_nonfinite(tmp_path):
    with pytest.raises(ValueError, match="durable_storage_not_configured"):
        DurableResearchStore("")
    with pytest.raises(ValueError, match="finite"):
        _store(tmp_path).append("ns", "k", {"v": float("nan")})


# --- stateful wrappers survive restart ------------------------------------

def test_replay_guard_survives_restart(tmp_path):
    guard = DurableReplayGuard(_store(tmp_path))
    assert guard.admit("msg-1") is True
    restarted = DurableReplayGuard(_store(tmp_path))
    assert restarted.admit("msg-1") is False  # not re-admitted
    assert restarted.admit("msg-2") is True


def test_experiment_registry_survives_restart_and_stays_immutable(tmp_path):
    registry = DurableExperimentRegistry(_store(tmp_path))
    result = registry.record({"lr": 0.1}, {"sharpe": 1.2})
    assert result["durable"] is True
    restarted = DurableExperimentRegistry(_store(tmp_path))
    record = restarted.get(result["experiment_id"])
    assert record["metrics"] == {"sharpe": 1.2}
    with pytest.raises(ValueError, match="immutable"):
        restarted.record({"lr": 0.1}, {"sharpe": 9.9})


def test_signal_ledger_survives_restart_idempotent(tmp_path):
    decision_id = f"dec-{uuid.uuid4().hex[:12]}"
    ledger = DurableSignalLedger(_store(tmp_path))
    first = ledger.resolve(_request(decision_id))
    restarted = DurableSignalLedger(_store(tmp_path))
    replay = restarted.resolve(_request(decision_id))
    assert replay["replayed"] is True
    assert replay["audit_sequence"] == first["audit_sequence"]
    assert restarted.verify()["valid"] is True
    assert restarted.verify()["durable"] is True


def test_strategy_registry_survives_restart(tmp_path):
    registry = DurableStrategyRegistry(_store(tmp_path))
    registry.register("alpha", "1.0.0", artifact_sha256=ART,
                      registered_by="alice", at=T)
    restarted = DurableStrategyRegistry(_store(tmp_path))
    record = restarted.get("alpha", "1.0.0")
    assert record["state"] == "draft"
    assert len(restarted.audit_log()) == 1


# --- production router wiring ----------------------------------------------

def _client(monkeypatch, tmp_path=None, env="development"):
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(TOKENS))
    monkeypatch.setenv("OSIRIS_ENV", env)
    if tmp_path is not None:
        monkeypatch.setenv("OSIRIS_RESEARCH_LAB_DB_PATH",
                           str(tmp_path / "research-lab.sqlite3"))
    else:
        monkeypatch.delenv("OSIRIS_RESEARCH_LAB_DB_PATH", raising=False)
    router_module._state_cache.clear()
    app = FastAPI()
    app.include_router(router_module.router)
    return TestClient(app)


def _auth():
    return {"Authorization": f"Bearer {TOKENS['analyst']}"}


def test_router_state_survives_restart_and_runs_recorded(
        monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    recorded = client.post("/research-lab/experiments/record", json={
        "config": {"lr": 0.2}, "metrics": {"sharpe": 0.9}})
    assert recorded.status_code == 200, recorded.text
    eid = recorded.json()["experiment_id"]
    msg_id = f"msg-{uuid.uuid4().hex[:12]}"
    admit = client.post("/research-lab/gated/reconcile/replay-admit",
                        json={"msg_id": msg_id}, headers=_auth())
    assert admit.json()["admitted"] is True
    drift = client.post("/research-lab/drift/psi",
                        json={"base": [0.1, 0.9], "cur": [0.2, 0.8]})
    assert drift.status_code == 200, drift.text

    # Simulate a process restart: drop every in-process singleton.
    router_module._state_cache.clear()
    client = _client(monkeypatch, tmp_path)
    fetched = client.post("/research-lab/gated/experiments/get",
                          json={"experiment_id": eid}, headers=_auth())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["metrics"] == {"sharpe": 0.9}
    replay = client.post("/research-lab/gated/reconcile/replay-admit",
                         json={"msg_id": msg_id}, headers=_auth())
    assert replay.json()["admitted"] is False
    status = client.get("/research-lab/gated/durable-storage/status",
                        headers=_auth())
    body = status.json()
    assert body["durable"] is True and body["valid"] is True
    assert body["namespaces"]["drift_runs"] == 1
    assert body["live_trading_authorized"] is False


def test_router_production_without_durable_path_fails_closed(
        monkeypatch):
    client = _client(monkeypatch, env="production")
    response = client.post("/research-lab/experiments/record", json={
        "config": {"lr": 0.3}, "metrics": {"sharpe": 1.0}})
    assert response.status_code == 503
    assert response.json()["detail"] == "durable_storage_not_configured"
    status = client.get("/research-lab/gated/durable-storage/status",
                        headers=_auth())
    assert status.json()["durable"] is False
    assert status.json()["stateful_routes_fail_closed"] is True
    router_module._state_cache.clear()
