"""Batch-G deepening: Systems 61 (deployment/rollback) + 63 (venue).

Paper-only throughout: system 61 never deploys (decision + rollback
plan only) and system 63 never routes (split plan only).  Known-value
assertions pin the Wilson bound, Dijkstra path cost, EWMA/trend and
allocation arithmetic; malformed input fails closed.
"""
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from osiris_api.deployment_rollout_engine import (
    RolloutRejected,
    evaluate_deployment_rollout,
    wilson_upper_bound,
)
from osiris_api.main import app
from osiris_api.venue_path_engine import (
    VenuePathRejected,
    allocate_paper_order,
    best_network_path,
    evaluate_venue_path_intelligence,
    venue_history_stats,
)

BASE = "/api/v1/intelligence/dashboard/systems-g"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-g"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-g"}


@pytest.fixture
def rbac(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-g",
        "analyst": "fixture-analyst-token-g",
    }))
    return TestClient(app)


# ----------------------------------------------------------------------
# System 61: staged paper-canary rollout engine
# ----------------------------------------------------------------------
_MANIFEST = {"model": "alpha", "version": "v2", "weights": "w-1"}
_DIGEST = hashlib.sha256(json.dumps(
    _MANIFEST, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _rollout_payload(**overrides):
    payload = {
        "candidate_version": "v2", "incumbent_version": "v1",
        "artifact": {"digest_sha256": _DIGEST, "manifest": dict(_MANIFEST)},
        "compatibility": {"candidate_schema_version": 3,
                          "incumbent_schema_version": 2,
                          "migration_reversible": True,
                          "feature_flag_kill_switch": True},
        "stages": [
            {"name": "canary", "paper_traffic_percent": 5,
             "min_samples": 1000, "max_error_rate": 0.01,
             "max_latency_p95_ms": 200, "min_soak_seconds": 600},
            {"name": "expand", "paper_traffic_percent": 25,
             "min_samples": 5000, "max_error_rate": 0.01,
             "max_latency_p95_ms": 200, "min_soak_seconds": 1800},
        ],
        "observations": [],
    }
    payload.update(overrides)
    return payload


def test_wilson_upper_bound_known_values():
    # Zero errors in 100 samples still allows ~3.7% true error rate.
    assert wilson_upper_bound(0, 100) == pytest.approx(0.036995, abs=1e-6)
    assert wilson_upper_bound(0, 1000) == pytest.approx(0.003827, abs=1e-6)
    assert wilson_upper_bound(2, 200) == pytest.approx(0.035722, abs=1e-6)
    with pytest.raises(RolloutRejected):
        wilson_upper_bound(5, 4)


def test_rollout_no_observations_advances_to_first_stage():
    out = evaluate_deployment_rollout(_rollout_payload())
    assert out["decision"] == "advance_to_next_stage"
    assert out["next_stage"] == "canary"
    assert out["artifact_digest_matches"] is True
    assert out["rollback_possible"] is True
    assert out["deployed"] is False
    assert out["production_deployment_authorized"] is False
    assert out["live_trading_authorized"] is False
    assert all(step["executable"] is False
               and step["requires_operator_approval"] is True
               for step in out["rollback_plan"])
    assert out["rollback_plan"][2]["action"] == \
        "run_reversible_down_migration"


def test_rollout_all_stages_pass_ready_for_review_not_promoted():
    out = evaluate_deployment_rollout(_rollout_payload(observations=[
        {"stage": "canary", "samples": 1000, "errors": 0,
         "latency_p95_ms": 120, "soak_seconds": 900},
        {"stage": "expand", "samples": 5000, "errors": 10,
         "latency_p95_ms": 150, "soak_seconds": 3600},
    ]))
    assert out["decision"] == "ready_for_paper_promotion_review"
    assert [r["verdict"] for r in out["stage_results"]] == \
        ["passed", "passed"]
    assert out["stage_results"][0]["error_rate_wilson_upper"] == \
        pytest.approx(0.003827, abs=1e-6)
    assert out["deployed"] is False


def test_rollout_small_sample_zero_errors_holds_not_passes():
    out = evaluate_deployment_rollout(_rollout_payload(observations=[
        {"stage": "canary", "samples": 100, "errors": 0,
         "latency_p95_ms": 100, "soak_seconds": 900}]))
    assert out["decision"] == "hold"
    assert out["stage_results"][0]["hold_reasons"] == \
        ["insufficient_samples"]


def test_rollout_error_breach_recommends_rollback():
    out = evaluate_deployment_rollout(_rollout_payload(observations=[
        {"stage": "canary", "samples": 1000, "errors": 50,
         "latency_p95_ms": 100, "soak_seconds": 900}]))
    assert out["decision"] == "rollback_recommended"
    assert "error_rate_upper_bound_above_ceiling" in \
        out["stage_results"][0]["breach_reasons"]


def test_rollout_digest_mismatch_and_irreversible_block_start():
    bad_digest = _rollout_payload(artifact={
        "digest_sha256": "0" * 64, "manifest": dict(_MANIFEST)})
    out = evaluate_deployment_rollout(bad_digest)
    assert out["decision"] == "do_not_start"
    assert out["blockers"] == ["artifact_digest_mismatch"]
    irreversible = _rollout_payload(compatibility={
        "candidate_schema_version": 3, "incumbent_schema_version": 2,
        "migration_reversible": False, "feature_flag_kill_switch": False})
    out = evaluate_deployment_rollout(irreversible)
    assert out["decision"] == "do_not_start"
    assert out["rollback_possible"] is False
    assert set(out["blockers"]) == {
        "irreversible_migration_rollback_impossible",
        "feature_flag_kill_switch_missing"}
    assert out["rollback_plan"][2]["action"] == \
        "schema_rollback_blocked_irreversible_migration"


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(extra=1),
    lambda p: p["stages"][0].update(paper_traffic_percent=60),
    lambda p: p["stages"][0].update(paper_traffic_percent=20),
    lambda p: p["stages"][1].update(paper_traffic_percent=5),
    lambda p: p.update(candidate_version="v1"),
    lambda p: p["artifact"].update(digest_sha256="XYZ"),
    lambda p: p.update(observations=[
        {"stage": "expand", "samples": 5000, "errors": 0,
         "latency_p95_ms": 1, "soak_seconds": 9999}]),
    lambda p: p.update(observations=[
        {"stage": "canary", "samples": True, "errors": 0,
         "latency_p95_ms": 1, "soak_seconds": 9999}]),
    lambda p: p.update(observations=[
        {"stage": "canary", "samples": 1000, "errors": 0,
         "latency_p95_ms": float("nan"), "soak_seconds": 9999}]),
])
def test_rollout_rejects_malformed(mutate):
    payload = _rollout_payload()
    mutate(payload)
    with pytest.raises(RolloutRejected):
        evaluate_deployment_rollout(payload)


# ----------------------------------------------------------------------
# System 63: network path + history + circuit + split engine
# ----------------------------------------------------------------------
def _edge(src, dst, p95, *, utilisation=0.0, jitter=0.0, loss=0.0,
          uptime=1.0):
    return {"from": src, "to": dst, "latency_p50_ms": p95 / 2,
            "latency_p95_ms": p95, "jitter_ms": jitter,
            "packet_loss_ratio": loss, "uptime_ratio": uptime,
            "utilisation_ratio": utilisation}


_EDGES = [_edge("src", "a", 10), _edge("a", "venue-x", 10),
          _edge("src", "venue-x", 100),
          _edge("src", "b", 5, utilisation=0.5),
          _edge("b", "venue-x", 5),
          _edge("src", "venue-y", 20, uptime=0.99, loss=0.01)]


def test_best_path_queueing_known_value():
    # Via b: 5/(1-0.5) + 5 = 15ms beats via a (20) and direct (100).
    out = best_network_path(_EDGES, source="src", target="venue-x")
    assert out["path"] == ["src", "b", "venue-x"]
    assert out["effective_latency_ms"] == pytest.approx(15.0)
    assert out["reliability"] == pytest.approx(1.0)
    direct = best_network_path(_EDGES, source="src", target="venue-y")
    # 20 + 1000*0.01 loss penalty = 30; reliability 0.99*0.99.
    assert direct["effective_latency_ms"] == pytest.approx(30.0)
    assert direct["reliability"] == pytest.approx(0.9801)


def test_best_path_saturated_and_disconnected_fail_closed():
    edges = [_edge("src", "venue-x", 5, utilisation=0.99)]
    out = best_network_path(edges, source="src", target="venue-x")
    assert out["reachable"] is False
    assert out["saturated_edges_excluded"] == 1
    assert out["effective_latency_ms"] is None


def test_history_stats_known_values():
    out = venue_history_stats([
        {"timestamp_epoch_seconds": 0, "latency_p95_ms": 10,
         "cost_bps": 2, "success": True},
        {"timestamp_epoch_seconds": 3600, "latency_p95_ms": 20,
         "cost_bps": 4, "success": True},
        {"timestamp_epoch_seconds": 7200, "latency_p95_ms": 30,
         "cost_bps": 6, "success": False},
    ])
    assert out["ewma_cost_bps"] == pytest.approx(4.5)
    assert out["ewma_latency_p95_ms"] == pytest.approx(22.5)
    assert out["cost_trend_bps_per_hour"] == pytest.approx(2.0)
    assert out["availability_ratio"] == pytest.approx(2 / 3)
    assert out["latency_cv"] == pytest.approx(0.408248, abs=1e-6)
    assert out["max_gap_seconds"] == 3600.0
    with pytest.raises(VenuePathRejected):
        venue_history_stats([
            {"timestamp_epoch_seconds": 10, "latency_p95_ms": 1,
             "cost_bps": 1, "success": True},
            {"timestamp_epoch_seconds": 10, "latency_p95_ms": 1,
             "cost_bps": 1, "success": True}])


def test_allocate_paper_order_caps_known_values():
    out = allocate_paper_order(
        [{"venue": "x", "cost_bps": 5, "depth_quantity": 100,
          "cap_multiplier": 1},
         {"venue": "y", "cost_bps": 9, "depth_quantity": 100,
          "cap_multiplier": 1}],
        order_size=100, max_venue_share=0.6)
    assert [a["allocated_quantity"] for a in out["allocations"]] == \
        [60.0, 40.0]
    assert out["weighted_average_cost_bps"] == pytest.approx(6.6)
    assert out["concentration_hhi"] == pytest.approx(0.52)
    assert out["fully_allocated"] is True and out["routed"] is False
    short = allocate_paper_order(
        [{"venue": "x", "cost_bps": 5, "depth_quantity": 10,
          "cap_multiplier": 1}], order_size=100, max_venue_share=0.6)
    assert short["unfilled_quantity"] == 90.0
    assert short["fully_allocated"] is False


def _history(last=10_000):
    return [{"timestamp_epoch_seconds": last - 7200 + i * 3600,
             "latency_p95_ms": 10 + i, "cost_bps": 2 + i,
             "success": True} for i in range(3)]


def _venue_payload():
    return {
        "source": "src", "order_size": 100, "max_venue_share": 0.6,
        "edges": [dict(e) for e in _EDGES],
        "circuit": {"failure_threshold": 3, "cooldown_seconds": 300,
                    "now_epoch_seconds": 10_000},
        "min_history_observations": 3, "max_history_age_seconds": 3600,
        "venues": [
            {"venue": "venue-x", "cost_bps": 5, "depth_quantity": 100,
             "consecutive_failures": 0,
             "last_failure_epoch_seconds": None, "history": _history()},
            {"venue": "venue-y", "cost_bps": 9, "depth_quantity": 100,
             "consecutive_failures": 5,
             "last_failure_epoch_seconds": 9_900,
             "history": _history()},
        ],
    }


def test_venue_path_composition_circuit_open_excluded():
    out = evaluate_venue_path_intelligence(_venue_payload())
    assert out["eligible_venues"] == ["venue-x"]
    y = out["venues"][1]
    assert y["circuit_state"] == "open"
    assert y["reasons"] == ["circuit_open_cooldown"]
    # Only x eligible: share cap 60 of 100, remainder honestly unfilled.
    assert out["split_plan"]["filled_quantity"] == 60.0
    assert out["split_plan"]["unfilled_quantity"] == 40.0
    assert out["routed"] is False and out["venue_contacted"] is False
    assert out["live_trading_authorized"] is False


def test_venue_path_half_open_after_cooldown_caps_share():
    payload = _venue_payload()
    payload["venues"][1]["last_failure_epoch_seconds"] = 9_000
    out = evaluate_venue_path_intelligence(payload)
    y = out["venues"][1]
    assert y["circuit_state"] == "half_open" and y["eligible"] is True
    alloc = {a["venue"]: a for a in out["split_plan"]["allocations"]}
    assert alloc["venue-x"]["allocated_quantity"] == 60.0
    assert alloc["venue-y"]["cap_quantity"] == 30.0  # 100*0.6*0.5
    assert out["split_plan"]["filled_quantity"] == 90.0


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(extra=1),
    lambda p: p["venues"][0].update(history=None),
    lambda p: p["venues"][0].update(consecutive_failures=9),
    lambda p: p["venues"].append(dict(p["venues"][0])),
    lambda p: p.update(order_size=0),
    lambda p: p["edges"].append(_edge("src", "venue-x", 1)),
])
def test_venue_path_fail_closed(mutate):
    payload = _venue_payload()
    mutate(payload)
    if payload["venues"][0].get("history") is None or \
            payload["venues"][0]["consecutive_failures"] == 9:
        out = evaluate_venue_path_intelligence(payload)
        assert "venue-x" not in out["eligible_venues"]
    else:
        with pytest.raises(VenuePathRejected):
            evaluate_venue_path_intelligence(payload)


# ----------------------------------------------------------------------
# RBAC routes
# ----------------------------------------------------------------------
def test_routes_rbac_and_honest_labels(rbac):
    assert rbac.post(f"{BASE}/61/deployment-rollout",
                     json=_rollout_payload()).status_code == 401
    assert rbac.post(f"{BASE}/61/deployment-rollout",
                     json=_rollout_payload(),
                     headers=VIEWER).status_code == 403
    ok = rbac.post(f"{BASE}/61/deployment-rollout",
                   json=_rollout_payload(), headers=ANALYST)
    assert ok.status_code == 200
    body = ok.json()
    assert body["decision"] == "advance_to_next_stage"
    assert body["deployed"] is False
    assert body["live_trading_authorized"] is False
    assert body["role"] == "analyst"
    bad = rbac.post(f"{BASE}/61/deployment-rollout",
                    json={"nope": 1}, headers=ANALYST)
    assert bad.status_code == 422

    assert rbac.post(f"{BASE}/63/venue-path",
                     json=_venue_payload(),
                     headers=VIEWER).status_code == 403
    ok = rbac.post(f"{BASE}/63/venue-path", json=_venue_payload(),
                   headers=ANALYST)
    assert ok.status_code == 200
    body = ok.json()
    assert body["eligible_venues"] == ["venue-x"]
    assert body["routed"] is False
    assert body["live_trading_authorized"] is False
