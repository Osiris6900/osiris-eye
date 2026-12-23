"""Systems 50/51/57/58 deepening: known values, fail-closed, RBAC routes.

All expected numbers below are computed by hand from the documented
formulas, not copied from the implementation's output.
"""
import json
import math

import pytest
from fastapi.testclient import TestClient

from osiris_api.causal_adversarial_engine import evaluate_causal_adversarial
from osiris_api.command_centre_ops import evaluate_command_centre_ops
from osiris_api.invariant_spec_engine import evaluate_invariant_spec
from osiris_api.main import app
from osiris_api.sre_slo_engine import evaluate_sre_slo


# ---------------------------------------------------------------- 50 ---
def test_50_triage_known_values():
    out = evaluate_command_centre_ops({
        "now_epoch_s": 10_000,
        "incidents": [
            # critical, age 1800, SLA 900 -> ratio 2, ack SLA 300 breached
            {"id": "inc-1", "component": "feed", "severity": "critical",
             "status": "open", "opened_at_epoch_s": 8_200},
            # high, age 3600, SLA 3600 -> ratio 1 (not breached), acked
            # after 600s within the 900s ack SLA
            {"id": "inc-2", "component": "ledger", "severity": "high",
             "status": "acknowledged", "opened_at_epoch_s": 6_400,
             "acknowledged_at_epoch_s": 7_000},
            {"id": "inc-3", "component": "feed", "severity": "low",
             "status": "resolved", "opened_at_epoch_s": 0},
        ]})
    assert out["system"] == 50 and out["overall_status"] == "critical"
    assert out["active_count"] == 2 and out["resolved_count"] == 1
    first, second = out["incidents"]  # sorted by triage score desc
    # score = 40 * (1 + min(2, 3)) + 10 unacked-breach bonus = 130
    assert first["id"] == "inc-1" and first["triage_score"] == 130.0
    assert first["sla_ratio"] == 2.0 and first["sla_breached"] is True
    assert first["ack_breached"] is True and first["escalation_level"] == 3
    # score = 25 * (1 + 1) = 50; ratio exactly 1 is not a breach
    assert second["triage_score"] == 50.0
    assert second["sla_breached"] is False
    assert second["ack_breached"] is False
    assert second["escalation_level"] == 2
    assert out["total_triage_score"] == 180.0
    assert out["sla_breach_count"] == 1 and out["ack_breach_count"] == 1
    assert out["recommended_actions"] == [{
        "incident_id": "inc-1",
        "action": "escalate_to_incident_commander", "escalation_level": 3,
        "executed": False, "requires_human_approval": True},
        {"incident_id": "inc-2", "action": "notify_component_owner",
         "escalation_level": 2, "executed": False,
         "requires_human_approval": True}]
    assert out["actions_executed"] is False
    assert out["external_ops_acceptance"] is False
    assert out["paper_only"] is True
    assert out["live_trading_authorized"] is False


def test_50_empty_is_not_healthy_and_duplicates_grouped():
    out = evaluate_command_centre_ops({"now_epoch_s": 100, "incidents": []})
    assert out["overall_status"] == "no_active_incidents_recorded"
    dup = evaluate_command_centre_ops({
        "now_epoch_s": 100,
        "incidents": [
            {"id": f"m{i}", "component": "feed", "severity": "medium",
             "status": "open", "opened_at_epoch_s": 90} for i in range(2)]})
    assert dup["duplicate_groups"] == [
        {"component": "feed", "severity": "medium", "active_count": 2}]
    assert dup["overall_status"] == "degraded"


@pytest.mark.parametrize("payload", [
    {"now_epoch_s": 10, "incidents": [{"id": "a", "component": "x",
     "severity": "critical", "status": "open", "opened_at_epoch_s": 11}]},
    {"now_epoch_s": 10, "incidents": [
        {"id": "a", "component": "x", "severity": "low", "status": "open",
         "opened_at_epoch_s": 0},
        {"id": "a", "component": "y", "severity": "low", "status": "open",
         "opened_at_epoch_s": 0}]},
    {"now_epoch_s": True, "incidents": []},
    {"now_epoch_s": 10, "incidents": [], "surprise": 1},
    {"now_epoch_s": 10, "incidents": [{"id": "a", "component": "x",
     "severity": "urgent", "status": "open", "opened_at_epoch_s": 0}]},
    {"now_epoch_s": 10, "incidents": [{"id": "a", "component": "x",
     "severity": "low", "status": "acknowledged",
     "opened_at_epoch_s": 0}]},
])
def test_50_fail_closed(payload):
    with pytest.raises(ValueError):
        evaluate_command_centre_ops(payload)


# ---------------------------------------------------------------- 51 ---
def test_51_slo_known_values():
    out = evaluate_sre_slo({
        "slo_target": 0.99,
        "windows": [
            {"name": "30d", "duration_hours": 720, "good_events": 990,
             "total_events": 1000},
            {"name": "1h", "duration_hours": 1, "good_events": 999,
             "total_events": 1000},
        ],
        "latency_ms_samples": [10, 20, 30, 40, 50, 60, 70, 80, 90, 100],
        "incident_durations_minutes": [30, 60],
        "observation_hours": 720})
    long_w, short_w = out["windows"]
    # 990/1000 = 0.99 availability; error 1% / allowed 1% -> burn 1
    assert long_w["availability"] == pytest.approx(0.99)
    assert long_w["burn_rate"] == pytest.approx(1.0)
    assert long_w["error_budget_remaining_fraction"] == pytest.approx(0.0)
    # 999/1000: error 0.1% / 1% -> burn 0.1, 90% budget remaining
    assert short_w["burn_rate"] == pytest.approx(0.1)
    assert short_w["error_budget_remaining_fraction"] == pytest.approx(0.9)
    assert out["max_burn_rate"] == pytest.approx(1.0)
    assert out["alert_level"] == "ticket_budget_burning"
    assert out["slo_met"] is True and out["longest_window"] == "30d"
    # nearest-rank: p50 -> 5th of 10 = 50; p95/p99 -> 10th = 100
    assert out["latency"]["p50_ms"] == 50
    assert out["latency"]["p95_ms"] == 100
    assert out["latency"]["p99_ms"] == 100
    assert out["latency"]["mean_ms"] == 55.0
    assert out["reliability"]["mttr_minutes"] == 45.0
    assert out["reliability"]["mtbf_hours"] == 360.0
    assert out["paged"] is False
    assert out["production_slo_evidence"] is False
    assert out["live_trading_authorized"] is False


def test_51_fast_burn_and_zero_event_window_is_unknown():
    out = evaluate_sre_slo({
        "slo_target": 0.99,
        "windows": [
            {"name": "1h", "duration_hours": 1, "good_events": 800,
             "total_events": 1000},  # 20% error / 1% allowed = burn 20
            {"name": "30d", "duration_hours": 720, "good_events": 0,
             "total_events": 0}]})
    assert out["windows"][0]["burn_rate"] == pytest.approx(20.0)
    assert out["alert_level"] == "page_fast_burn"
    assert out["windows"][1]["state"] == "unknown"
    assert out["windows"][1]["availability"] is None
    assert out["slo_met"] is None  # longest window has no data
    assert out["verdict"] == "unknown_no_data_in_longest_window"


@pytest.mark.parametrize("payload", [
    {"slo_target": 1.0, "windows": [{"name": "w", "duration_hours": 1,
     "good_events": 1, "total_events": 1}]},
    {"slo_target": 0.99, "windows": [{"name": "w", "duration_hours": 1,
     "good_events": 2, "total_events": 1}]},
    {"slo_target": 0.99, "windows": [{"name": "w", "duration_hours": 1,
     "good_events": True, "total_events": 1}]},
    {"slo_target": 0.99, "windows": []},
    {"slo_target": float("nan"), "windows": [{"name": "w",
     "duration_hours": 1, "good_events": 1, "total_events": 1}]},
])
def test_51_fail_closed(payload):
    with pytest.raises(ValueError):
        evaluate_sre_slo(payload)


# ---------------------------------------------------------------- 57 ---
def test_57_stratified_ipw_evalue_adversarial_known_values():
    out = evaluate_causal_adversarial({
        "strata": [
            {"name": "a", "population_weight": 0.5,
             "treated_outcomes": [3, 5], "control_outcomes": [1, 3]},
            {"name": "b", "population_weight": 0.5,
             "treated_outcomes": [6, 8], "control_outcomes": [2, 4]}],
        "ipw_observations": [
            {"outcome": 4, "treated": True, "propensity": 0.5},
            {"outcome": 6, "treated": True, "propensity": 0.5},
            {"outcome": 1, "treated": False, "propensity": 0.5},
            {"outcome": 3, "treated": False, "propensity": 0.5}],
        "risk_ratio": 2.0,
        "adversarial": {"weights": {"a": 2, "b": -1},
                        "features": {"a": 3, "b": 1},
                        "threshold": 0, "epsilon": 1}})
    # stratum effects 2 and 4, weights 1/2 each -> ATE 3
    assert out["stratified"]["ate"] == 3.0
    # each stratum var contribution 0.25*(2/2 + 2/2) = 0.5 -> SE = 1
    assert out["stratified"]["standard_error"] == pytest.approx(1.0)
    assert out["stratified"]["ci95"] == pytest.approx([1.04, 4.96])
    # propensity 1/2 everywhere: Hajek IPW = difference in means = 5-2
    assert out["ipw"]["ate"] == 3.0
    assert out["ipw"]["effective_sample_size_treated"] == 2.0
    assert out["ipw"]["overlap_warning"] is False
    # E-value for RR=2 is 2 + sqrt(2)
    assert out["sensitivity"]["e_value"] == pytest.approx(2 + math.sqrt(2))
    adv = out["adversarial"]
    assert adv["score"] == 5.0 and adv["weight_l1_norm"] == 3.0
    assert adv["worst_case_score_range"] == [2.0, 8.0]
    assert adv["robust_at_epsilon"] is True
    assert adv["epsilon_to_flip"] == pytest.approx(5 / 3)
    assert out["causal_claim_validated"] is False
    assert out["diagnostic_only"] is True
    assert out["live_trading_authorized"] is False


def test_57_evalue_symmetric_and_not_robust_at_large_epsilon():
    out = evaluate_causal_adversarial({
        "risk_ratio": 0.5,
        "adversarial": {"weights": {"a": 2, "b": -1},
                        "features": {"a": 3, "b": 1},
                        "threshold": 0, "epsilon": 2}})
    assert out["sensitivity"]["e_value"] == pytest.approx(2 + math.sqrt(2))
    assert out["adversarial"]["robust_at_epsilon"] is False
    assert out["stratified"] is None and out["ipw"] is None


@pytest.mark.parametrize("payload", [
    {},
    {"strata": [{"name": "a", "population_weight": 0.4,
                 "treated_outcomes": [1, 2], "control_outcomes": [1, 2]}]},
    {"ipw_observations": [
        {"outcome": 1, "treated": True, "propensity": 1.0},
        {"outcome": 1, "treated": False, "propensity": 0.5}]},
    {"ipw_observations": [
        {"outcome": 1, "treated": True, "propensity": 0.5},
        {"outcome": 2, "treated": True, "propensity": 0.5}]},
    {"risk_ratio": 0},
    {"adversarial": {"weights": {"a": 0}, "features": {"a": 1},
                     "threshold": 0, "epsilon": 1}},
    {"adversarial": {"weights": {"a": 1}, "features": {"b": 1},
                     "threshold": 0, "epsilon": 1}},
    {"surprise": 1},
])
def test_57_fail_closed(payload):
    with pytest.raises(ValueError):
        evaluate_causal_adversarial(payload)


# ---------------------------------------------------------------- 58 ---
TRACE = [
    {"exposure": 0, "kill": False, "alarm": False, "halted": False,
     "live": False},
    {"exposure": 1, "kill": False, "alarm": False, "halted": False,
     "live": False},
    {"exposure": 2, "kill": True, "alarm": True, "halted": False,
     "live": False},
    {"exposure": 2, "kill": True, "alarm": False, "halted": True,
     "live": False},
]


def test_58_temporal_properties_known_values():
    out = evaluate_invariant_spec({
        "trace": TRACE,
        "properties": [
            {"id": "cap", "kind": "always", "field": "exposure",
             "operator": "le", "value": 2},
            {"id": "no-live", "kind": "never", "field": "live",
             "operator": "eq", "value": True},
            {"id": "kill-soon", "kind": "eventually_within",
             "field": "kill", "operator": "eq", "value": True, "steps": 2},
            {"id": "alarm-halts", "kind": "response_within",
             "trigger": {"field": "alarm", "operator": "eq", "value": True},
             "response": {"field": "halted", "operator": "eq",
                          "value": True},
             "steps": 1},
            {"id": "exposure-mono", "kind": "monotonic",
             "field": "exposure", "direction": "nondecreasing"},
        ]})
    assert out["verdict"] == "holds_on_trace" and out["pass"] is True
    by_id = {p["id"]: p for p in out["properties"]}
    assert by_id["kill-soon"]["first_satisfying_index"] == 2
    assert by_id["alarm-halts"]["trigger_count"] == 1
    assert out["unbounded_proof"] is False
    assert out["production_certification"] is False
    assert out["live_trading_authorized"] is False


def test_58_violation_counterexample_and_vacuity():
    out = evaluate_invariant_spec({
        "trace": TRACE,
        "properties": [
            {"id": "cap", "kind": "always", "field": "exposure",
             "operator": "le", "value": 1},
            {"id": "never-fires", "kind": "response_within",
             "trigger": {"field": "exposure", "operator": "gt",
                         "value": 99},
             "response": {"field": "halted", "operator": "eq",
                          "value": True},
             "steps": 1},
        ]})
    assert out["verdict"] == "violated_on_trace" and out["pass"] is False
    assert out["violated_property_ids"] == ["cap"]
    assert out["vacuous_property_ids"] == ["never-fires"]
    cap = out["properties"][0]
    assert cap["first_counterexample_index"] == 2  # exposure first hits 2

    vacuous_only = evaluate_invariant_spec({
        "trace": TRACE,
        "properties": [{"id": "never-fires", "kind": "response_within",
                        "trigger": {"field": "exposure", "operator": "gt",
                                    "value": 99},
                        "response": {"field": "halted", "operator": "eq",
                                     "value": True},
                        "steps": 1}]})
    assert vacuous_only["verdict"] == "inconclusive_vacuous"
    assert vacuous_only["pass"] is False


def test_58_missing_field_is_violation_not_skip():
    out = evaluate_invariant_spec({
        "trace": [{"exposure": 0}, {"other": 1}],
        "properties": [{"id": "cap", "kind": "always", "field": "exposure",
                        "operator": "le", "value": 2}]})
    assert out["pass"] is False
    assert out["properties"][0]["first_counterexample_index"] == 1


@pytest.mark.parametrize("payload", [
    {"trace": [], "properties": [{"id": "x", "kind": "always",
     "field": "a", "operator": "le", "value": 1}]},
    {"trace": [{"a": 1}], "properties": [{"id": "x", "kind": "sometimes",
     "field": "a", "operator": "le", "value": 1}]},
    {"trace": [{"a": 1}], "properties": [
        {"id": "x", "kind": "always", "field": "a", "operator": "le",
         "value": 1},
        {"id": "x", "kind": "never", "field": "a", "operator": "gt",
         "value": 1}]},
    {"trace": [{"a": float("inf")}], "properties": [
        {"id": "x", "kind": "always", "field": "a", "operator": "le",
         "value": 1}]},
    {"trace": [{"a": 1}], "properties": [
        {"id": "x", "kind": "always", "field": "a", "operator": "lt",
         "value": True}]},
])
def test_58_fail_closed(payload):
    with pytest.raises(ValueError):
        evaluate_invariant_spec(payload)


# -------------------------------------------------------------- routes ---
BASE = "/api/v1/intelligence/systems-f"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-f"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-f"}
ENDPOINTS = ["/command-centre/triage", "/sre/slo",
             "/causal-adversarial/evaluate", "/invariants/check"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-f",
        "analyst": "fixture-analyst-token-f"}))
    return TestClient(app)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_routes_viewer_403_before_validation_and_anonymous_401(
        client, endpoint):
    garbage = {"bogus": True}
    assert client.post(BASE + endpoint, json=garbage,
                       headers=VIEWER).status_code == 403
    assert client.post(BASE + endpoint, json=garbage).status_code == 401
    assert client.post(BASE + endpoint, json=garbage,
                       headers=ANALYST).status_code == 422


def test_routes_analyst_evaluations_succeed_paper_only(client):
    cases = [
        ("/command-centre/triage",
         {"now_epoch_s": 100, "incidents": []}, 50),
        ("/sre/slo",
         {"slo_target": 0.99, "windows": [
             {"name": "30d", "duration_hours": 720, "good_events": 990,
              "total_events": 1000}]}, 51),
        ("/causal-adversarial/evaluate", {"risk_ratio": 2.0}, 57),
        ("/invariants/check",
         {"trace": TRACE, "properties": [
             {"id": "cap", "kind": "always", "field": "exposure",
              "operator": "le", "value": 2}]}, 58),
    ]
    for endpoint, payload, system in cases:
        response = client.post(BASE + endpoint, json=payload,
                               headers=ANALYST)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["system"] == system
        assert body["paper_only"] is True
        assert body["live_trading_authorized"] is False
        assert body["role"] == "analyst"
        assert response.headers["cache-control"] == "no-store"
