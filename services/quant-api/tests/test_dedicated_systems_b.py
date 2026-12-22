"""Dedicated modules for Systems 38/49/56/58/61/63 + gated routes.

Paper-only throughout: local training is labelled not-distributed,
venue comparison never routes, rollback never deploys to production,
formal checks are bounded, PIT/graph stores fetch nothing.
"""
import json

import pytest
from fastapi.testclient import TestClient

from osiris_api.distributed_ai_runtime import (
    TrainingRejected,
    run_local_training,
)
from osiris_api.formal_verification import (
    model_check_risk_machine,
    property_check_kill_switch,
    property_check_risk_gate,
    verify_risk_and_kill_switch,
)
from osiris_api.knowledge_graph import GraphRejected, KnowledgeGraph
from osiris_api.main import app
from osiris_api.model_rollback import (
    ModelDeploymentController,
    RollbackRejected,
    evaluate_model_rollback,
)
from osiris_api.pit_store import PitRejected, PitStore, evaluate_pit_store
from osiris_api.venue_intelligence import VenueRejected, compare_venues

BASE = "/api/v1/intelligence/dashboard/dedicated"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-b"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-b"}


@pytest.fixture
def rbac(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-b",
        "analyst": "fixture-analyst-token-b",
    }))
    return TestClient(app)


# ----------------------------------------------------------------------
# System 38: PIT store
# ----------------------------------------------------------------------
def _pit_record(value, available="2026-01-02T00:00:00Z",
                event="2026-01-01T00:00:00Z"):
    return {"dataset": "macro", "entity": "CPI", "source": "fixture",
            "event_time": event, "available_at": available,
            "payload": {"value": value}}


def test_pit_as_of_never_sees_backfill_before_ingestion():
    store = PitStore()
    store.append(_pit_record(1.0), ingested_at="2026-01-02T01:00:00Z")
    # Restatement published Jan 3 but only ingested Jan 20 (backfill).
    late = store.append(_pit_record(2.0, available="2026-01-03T00:00:00Z"),
                        ingested_at="2026-01-20T00:00:00Z")
    assert late["revision"] == 2
    assert "late_ingestion" in late["backfill_flags"]
    assert "restatement" in late["backfill_flags"]
    # As known on Jan 10, only revision 1 existed for us: no lookahead.
    known = store.as_of("macro", "CPI", known_at="2026-01-10T00:00:00Z")
    assert known["payload"] == {"value": 1.0}
    assert known["revision"] == 1
    known_later = store.as_of("macro", "CPI",
                              known_at="2026-01-21T00:00:00Z")
    assert known_later["payload"] == {"value": 2.0}
    assert store.as_of("macro", "CPI",
                       known_at="2026-01-01T12:00:00Z") is None
    assert [r["revision"] for r in store.history(
        "macro", "CPI", event_time="2026-01-01T00:00:00Z")] == [1, 2]
    report = store.backfill_report()
    assert report["backfilled_records"] == 1
    assert report["by_flag"]["late_ingestion"] == 1
    assert store.verify_chain()["pass"] is True
    assert store.watermark("macro") == "2026-01-03T00:00:00+00:00"


def test_pit_behind_watermark_and_fail_closed():
    store = PitStore()
    store.append(_pit_record(1.0, available="2026-02-01T00:00:00Z",
                             event="2026-01-15T00:00:00Z"),
                 ingested_at="2026-02-01T01:00:00Z")
    behind = store.append(_pit_record(0.5),
                          ingested_at="2026-02-02T00:00:00Z")
    assert "behind_watermark" in behind["backfill_flags"]
    with pytest.raises(PitRejected):  # event after availability
        store.append(_pit_record(1.0, available="2025-12-31T00:00:00Z"),
                     ingested_at="2026-01-02T00:00:00Z")
    with pytest.raises(PitRejected):  # naive timestamp
        store.append(_pit_record(1.0), ingested_at="2026-01-02T00:00:00")
    with pytest.raises(PitRejected):  # empty payload
        bad = _pit_record(1.0)
        bad["payload"] = {}
        store.append(bad, ingested_at="2026-01-02T00:00:00Z")
    result = evaluate_pit_store(
        [{**_pit_record(3.0), "ingested_at": "2026-01-02T01:00:00Z"}],
        [{"dataset": "macro", "entity": "CPI",
          "known_at": "2026-01-05T00:00:00Z"}])
    assert result["system"] == 38
    assert result["as_of_answers"][0]["payload"] == {"value": 3.0}
    assert result["live_trading_authorized"] is False


# ----------------------------------------------------------------------
# System 49: knowledge graph
# ----------------------------------------------------------------------
def _graph():
    graph = KnowledgeGraph()
    for node, kind in [("storm", "event"), ("flood", "event"),
                       ("port", "asset"), ("oil", "asset"),
                       ("insurer", "company"), ("isolated", "event")]:
        graph.add_node(node, kind)
    graph.add_edge("storm", "flood", "causes", weight=0.9,
                   provenance="fixture")
    graph.add_edge("flood", "port", "disrupts", weight=0.8,
                   provenance="fixture")
    graph.add_edge("port", "oil", "ships", weight=0.5,
                   provenance="fixture")
    graph.add_edge("storm", "insurer", "exposes", weight=0.6,
                   provenance="fixture")
    graph.add_edge("flood", "insurer", "exposes", weight=0.7,
                   provenance="fixture")
    return graph


def test_knowledge_graph_engine():
    graph = _graph()
    path = graph.shortest_path("storm", "oil")
    assert path["path"] == ["storm", "flood", "port", "oil"]
    assert path["strength"] == pytest.approx(0.9 * 0.8 * 0.5)
    assert graph.shortest_path("oil", "storm") is None  # directed
    strength = graph.relationship_strength("storm", "insurer")
    assert strength["connected"] is True
    assert strength["causal_claim"] is False
    assert graph.reachable("storm", max_depth=1) == {
        "flood": 1, "insurer": 1}
    assert [n["neighbor"] for n in graph.neighbors("storm")] == [
        "flood", "insurer"]
    candidates = graph.correlation_candidates(min_jaccard=0.1)
    assert any(set(c["pair"]) == {"storm", "flood"}
               for c in candidates)
    integrity = graph.integrity_report()
    assert integrity["nodes"] == 6 and integrity["edges"] == 5
    assert integrity["orphan_nodes"] == ["isolated"]
    assert integrity["dangling_edges"] == 0


def test_knowledge_graph_fail_closed():
    graph = _graph()
    with pytest.raises(GraphRejected):  # dangling edge
        graph.add_edge("storm", "ghost", "causes", weight=0.5,
                       provenance="fixture")
    with pytest.raises(GraphRejected):  # self-loop
        graph.add_edge("storm", "storm", "causes", weight=0.5,
                       provenance="fixture")
    with pytest.raises(GraphRejected):  # weight out of (0, 1]
        graph.add_edge("storm", "oil", "causes", weight=1.5,
                       provenance="fixture")
    with pytest.raises(GraphRejected):  # duplicate triple
        graph.add_edge("storm", "flood", "causes", weight=0.1,
                       provenance="fixture")
    with pytest.raises(GraphRejected):  # no provenance
        graph.add_edge("storm", "oil", "causes", weight=0.5,
                       provenance="")
    with pytest.raises(GraphRejected):
        graph.add_node("storm", "event")


# ----------------------------------------------------------------------
# System 56: local training runtime (honestly labelled)
# ----------------------------------------------------------------------
def test_local_training_learns_and_labels_honestly():
    result = run_local_training({
        "workers": 4, "rounds": 30, "learning_rate": 0.5,
        "synthetic": {"seed": 7, "samples": 200, "dimension": 3}})
    assert result["status"] == "completed"
    assert result["final_loss"] < result["initial_loss"] * 0.1
    assert result["distributed"] is False
    assert result["network_used"] is False
    assert result["multi_host_evidence"] is False
    assert result["execution_scope"] == "local_single_host_threads"
    assert result["synthetic_data"] is True
    assert len(result["checkpoints"]) == 30
    assert result["checkpoints"][1]["parent_hash"] == \
        result["checkpoints"][0]["checkpoint_hash"]


def test_local_training_failure_recovery_and_budget():
    config = {"workers": 2, "rounds": 6, "learning_rate": 0.5,
              "fail_worker_at_round": 3, "max_restarts": 1,
              "synthetic": {"seed": 1, "samples": 40, "dimension": 2}}
    recovered = run_local_training(config)
    assert recovered["status"] == "completed"
    assert recovered["restarts_used"] == 1
    assert recovered["events"][0]["recovery"] == \
        "restarted_from_checkpoint"
    no_budget = run_local_training({**config, "max_restarts": 0})
    assert no_budget["status"] == "failed"
    assert no_budget["failure_reason"] == "restart_budget_exhausted"
    first_round = run_local_training(
        {**config, "fail_worker_at_round": 1})
    assert first_round["status"] == "failed"
    assert first_round["failure_reason"] == \
        "worker_failure_without_checkpoint"


def test_local_training_resume_and_validation():
    first = run_local_training({
        "workers": 2, "rounds": 3, "learning_rate": 0.5,
        "synthetic": {"seed": 3, "samples": 40, "dimension": 2}})
    checkpoint = first["checkpoints"][-1]
    resumed = run_local_training({
        "workers": 2, "rounds": 5, "learning_rate": 0.5,
        "synthetic": {"seed": 3, "samples": 40, "dimension": 2},
        "resume_from": {"round": checkpoint["round"],
                        "weights": checkpoint["weights"],
                        "parent_hash": checkpoint["parent_hash"],
                        "checkpoint_hash": checkpoint["checkpoint_hash"]}})
    assert resumed["status"] == "completed"
    assert resumed["rounds_completed"] == 2
    tampered = {"round": checkpoint["round"],
                "weights": [9.9, 9.9],
                "parent_hash": checkpoint["parent_hash"],
                "checkpoint_hash": checkpoint["checkpoint_hash"]}
    with pytest.raises(TrainingRejected):
        run_local_training({
            "workers": 2, "rounds": 5, "learning_rate": 0.5,
            "synthetic": {"seed": 3, "samples": 40, "dimension": 2},
            "resume_from": tampered})
    with pytest.raises(TrainingRejected):  # non-finite feature
        run_local_training({"workers": 1, "rounds": 1,
                            "learning_rate": 0.1,
                            "rows": [[float("nan")]], "targets": [1.0]})
    with pytest.raises(TrainingRejected):  # worker cap
        run_local_training({"workers": 99, "rounds": 1,
                            "learning_rate": 0.1,
                            "synthetic": {"seed": 1, "samples": 10,
                                          "dimension": 1}})


# ----------------------------------------------------------------------
# System 58: formal verification
# ----------------------------------------------------------------------
def test_formal_verification_all_layers_pass():
    result = verify_risk_and_kill_switch(samples=500)
    assert result["pass"] is True
    assert result["unbounded_proof"] is False
    assert result["production_certification"] is False
    model = result["bounded_model_check"]
    assert model["states_checked"] > 10
    assert model["transitions_checked"] > model["states_checked"]
    assert model["counterexample"] is None
    for layer in ("risk_gate_properties", "kill_switch_properties"):
        assert all(p["pass"] for p in result[layer]["properties"].values())
        assert all(p["cases"] > 0
                   for p in result[layer]["properties"].values())


def test_formal_verification_units():
    assert model_check_risk_machine(
        max_exposure_units=0, max_loss_units=0, max_depth=4)["pass"]
    risk = property_check_risk_gate(samples=100)
    assert risk["properties"][
        "pretrade_clears_only_when_all_guards_clear"]["cases"] == 60
    kill = property_check_kill_switch()
    assert kill["pass"] is True


# ----------------------------------------------------------------------
# System 61: model rollback
# ----------------------------------------------------------------------
def _controller():
    controller = ModelDeploymentController(breach_windows=2)
    controller.register("v1", baseline_error_rate=0.01)
    controller.register("v2", baseline_error_rate=0.01)
    controller.activate_paper("v1")  # bootstrap incumbent
    return controller


def test_shadow_compare_gates_activation():
    controller = _controller()
    with pytest.raises(RollbackRejected):  # no shadow evidence yet
        controller.activate_paper("v2")
    bad = controller.shadow_compare(
        "v2", "v1", samples=500, candidate_error_rate=0.09,
        incumbent_error_rate=0.01, candidate_latency_p95_ms=100,
        incumbent_latency_p95_ms=100)
    assert bad["shadow"]["passed"] is False
    with pytest.raises(RollbackRejected):
        controller.activate_paper("v2")
    good = controller.shadow_compare(
        "v2", "v1", samples=500, candidate_error_rate=0.012,
        incumbent_error_rate=0.01, candidate_latency_p95_ms=110,
        incumbent_latency_p95_ms=100)
    assert good["shadow"]["passed"] is True
    assert controller.activate_paper("v2")["active_version"] == "v2"


def test_auto_rollback_on_sustained_degradation():
    controller = _controller()
    controller.shadow_compare(
        "v2", "v1", samples=500, candidate_error_rate=0.012,
        incumbent_error_rate=0.01, candidate_latency_p95_ms=100,
        incumbent_latency_p95_ms=100)
    controller.activate_paper("v2")
    first = controller.observe_health(
        "v2", error_rate=0.20, latency_p95_ms=100)
    assert first["auto_rolled_back"] is False  # one window: not yet
    assert first["consecutive_breaches"] == 1
    healthy = controller.observe_health(
        "v2", error_rate=0.01, latency_p95_ms=100)
    assert healthy["consecutive_breaches"] == 0  # reset on recovery
    controller.observe_health("v2", error_rate=0.20, latency_p95_ms=100)
    second = controller.observe_health(
        "v2", error_rate=0.20, latency_p95_ms=100)
    assert second["auto_rolled_back"] is True
    assert second["rolled_back_to"] == "v1"
    assert second["active_version"] == "v1"
    assert second["versions"]["v2"] == "rolled_back"
    assert second["production_deployment_authorized"] is False
    assert controller.verify_audit_chain() is True


def test_manual_rollback_and_fail_closed():
    controller = _controller()
    with pytest.raises(RollbackRejected):  # nothing to restore
        controller.rollback(reason="bad")
    controller.shadow_compare(
        "v2", "v1", samples=500, candidate_error_rate=0.01,
        incumbent_error_rate=0.01, candidate_latency_p95_ms=100,
        incumbent_latency_p95_ms=100)
    controller.activate_paper("v2")
    with pytest.raises(RollbackRejected):  # reason mandatory
        controller.rollback(reason="")
    result = controller.rollback(reason="operator decision")
    assert result["rolled_back_from"] == "v2"
    assert result["rolled_back_to"] == "v1"
    scenario = evaluate_model_rollback({
        "versions": [{"version": "a", "baseline_error_rate": 0.01}],
        "steps": [{"action": "activate", "version": "a"},
                  {"action": "rollback", "reason": "x"},
                  {"action": "activate", "version": "a"}]})
    assert scenario["steps"][1]["rejected"] == \
        "no_previous_version_to_restore"
    assert len(scenario["steps"]) == 2  # replay stops, fail closed
    assert scenario["audit_chain_valid"] is True


# ----------------------------------------------------------------------
# System 63: venue intelligence
# ----------------------------------------------------------------------
def _venue(name, **overrides):
    row = {"venue": name, "bid": 99.9, "ask": 100.1, "taker_fee_bps": 2.0,
           "maker_fee_bps": 0.5, "latency_p50_ms": 5,
           "latency_p95_ms": 20, "depth_quantity": 1000,
           "fill_ratio": 0.98, "adverse_selection_bps": 0.3,
           "quote_age_seconds": 1, "uptime_ratio": 0.999}
    row.update(overrides)
    return row


def test_venue_intelligence_ranks_by_effective_cost():
    result = compare_venues([
        _venue("cheap-slow", taker_fee_bps=0.5, latency_p95_ms=900),
        _venue("balanced"),
        _venue("expensive", taker_fee_bps=10.0),
    ], order_size=10)
    assert result["system"] == 63
    assert result["best_venue"] == "balanced"
    assert result["ranked_eligible_venues"][0] == "balanced"
    assert result["routed"] is False
    assert result["routing_authorized"] is False
    balanced = next(v for v in result["venues"]
                    if v["venue"] == "balanced")
    assert balanced["cost_breakdown_bps"]["taker_fee"] == 2.0
    assert balanced["effective_cost_bps"] == pytest.approx(
        sum(balanced["cost_breakdown_bps"].values()))
    assert 0 < balanced["liquidity_score"] < 1
    assert 0 < balanced["fill_quality_score"] <= 1


def test_venue_intelligence_fail_closed_eligibility():
    result = compare_venues([
        _venue("stale", quote_age_seconds=3600),
        _venue("crossed", bid=101.0, ask=100.0),
        _venue("unknown-fill", fill_ratio=None),
        _venue("no-depth", depth_quantity=0),
        _venue("ok"),
    ])
    by_name = {v["venue"]: v for v in result["venues"]}
    assert by_name["stale"]["reasons"] == ["stale_quote"]
    assert "crossed_book" in by_name["crossed"]["reasons"]
    assert "fill_quality_unknown" in by_name["unknown-fill"]["reasons"]
    assert "no_displayed_depth" in by_name["no-depth"]["reasons"]
    assert result["ranked_eligible_venues"] == ["ok"]
    assert all(v["routed"] is False for v in result["venues"])
    with pytest.raises(VenueRejected):
        compare_venues([_venue("x", bid=float("nan"))])
    with pytest.raises(VenueRejected):
        compare_venues([_venue("x"), _venue("x")])
    with pytest.raises(VenueRejected):
        compare_venues([])


# ----------------------------------------------------------------------
# Gated routes
# ----------------------------------------------------------------------
def test_dedicated_routes_rbac(rbac):
    payload = {"venues": [_venue("ok")]}
    assert rbac.post(f"{BASE}/venue-intelligence",
                     json=payload).status_code == 401
    assert rbac.post(f"{BASE}/venue-intelligence", json=payload,
                     headers=VIEWER).status_code == 403
    response = rbac.post(f"{BASE}/venue-intelligence", json=payload,
                         headers=ANALYST)
    assert response.status_code == 200
    body = response.json()
    assert body["best_venue"] == "ok"
    assert body["routed"] is False
    assert body["live_trading_authorized"] is False
    assert response.headers["cache-control"] == "no-store"


def test_dedicated_routes_all_systems(rbac):
    pit = rbac.post(f"{BASE}/pit-store", headers=ANALYST, json={
        "records": [{**_pit_record(1.0),
                     "ingested_at": "2026-01-02T01:00:00Z"}]})
    assert pit.status_code == 200 and pit.json()["system"] == 38

    graph = rbac.post(f"{BASE}/knowledge-graph", headers=ANALYST, json={
        "nodes": [{"id": "a", "kind": "event"},
                  {"id": "b", "kind": "asset"}],
        "edges": [{"src": "a", "dst": "b", "rel": "affects",
                   "weight": 0.5, "provenance": "fixture"}],
        "queries": [{"type": "path", "src": "a", "dst": "b"}]})
    assert graph.status_code == 200 and graph.json()["system"] == 49
    assert graph.json()["answers"][0]["path"] == ["a", "b"]

    training = rbac.post(f"{BASE}/distributed-ai", headers=ANALYST, json={
        "workers": 2, "rounds": 3, "learning_rate": 0.5,
        "synthetic": {"seed": 1, "samples": 20, "dimension": 2}})
    assert training.status_code == 200
    assert training.json()["distributed"] is False

    formal = rbac.post(f"{BASE}/formal-verification", headers=ANALYST,
                       json={"samples": 100, "max_depth": 6})
    assert formal.status_code == 200 and formal.json()["pass"] is True

    rollback = rbac.post(f"{BASE}/model-rollback", headers=ANALYST, json={
        "versions": [{"version": "v1", "baseline_error_rate": 0.01}],
        "steps": [{"action": "activate", "version": "v1"}]})
    assert rollback.status_code == 200
    assert rollback.json()["active_version"] == "v1"

    invalid = rbac.post(f"{BASE}/pit-store", headers=ANALYST,
                        json={"records": []})
    assert invalid.status_code == 422
