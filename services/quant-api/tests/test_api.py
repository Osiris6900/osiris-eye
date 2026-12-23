from fastapi.testclient import TestClient

from osiris_api.control_plane.clock import current_clock_health
from osiris_api.main import app

client = TestClient(app)

_ANALYST = {"Authorization": "Bearer fixture-analyst-token-rbac41"}


def _analyst_headers(monkeypatch, tmp_path):
    """research-read role auth for the RBAC-gated GET routes."""
    import json as _json

    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", _json.dumps(
        {"analyst": "fixture-analyst-token-rbac41"}))
    return _ANALYST



def test_health_is_research_only():
    response = client.get("/health")
    assert response.status_code == 200
    clock = current_clock_health()
    # Status is earned, not hardcoded: ok only when the clock reads
    # healthy (the store probe must pass for a 200 at all).
    assert response.json() == {
        "status": "ok" if clock.get("status") == "healthy" else "degraded",
        "mode": "research_only",
        "live_execution": False,
        "data_store": "sqlite",
        "module_count": 107,
        "clock_health": clock,
    }


def test_options_iv_endpoint():
    response = client.post(
        "/research/options-iv",
        params=[("target_iv", 0.3), ("peer_ivs", 0.1), ("peer_ivs", 0.2), ("peer_ivs", 0.3)],
    )
    assert response.status_code == 200
    assert response.json()["iv_zscore"] > 0


def test_invalid_research_input_returns_422():
    response = client.post(
        "/research/liquidity", params={"half_spread": -0.1, "slippage": 0.02}
    )
    assert response.status_code == 422


def test_risk_endpoint_never_enables_execution():
    response = client.post(
        "/risk/check",
        json={
            "quantity": 1,
            "price": 100,
            "current_position_notional": 0,
            "daily_pnl": 0,
        },
    )
    assert response.status_code == 200
    assert response.json()["allowed"] is True
    assert response.json()["execution"] == "disabled"



def test_data_audit_blocks_duplicate_and_stale_records():
    record = {
        "dataset": "prices", "record_key": "A-1", "source": "vendor",
        "event_time": "2026-11-02T10:00:00Z",
        "available_at": "2026-11-02T10:00:01Z", "payload": {"close": 100},
    }
    response = client.post("/data/audit", json={
        "records": [record, record], "as_of": "2026-11-02T10:00:10Z",
        "max_age_seconds": 30,
    })
    assert response.status_code == 200
    assert response.json()["status"] == "blocked"
    assert response.json()["new_risk_allowed"] is False


def test_backtest_applies_previous_period_signal_and_costs():
    response = client.post("/research/backtest/simulate", json={
        "signals": [0, 1, 1], "asset_returns": [0, 0.1, 0.1],
        "cost_bps_per_unit_turnover": 10,
    })
    assert response.status_code == 200
    result = response.json()
    assert result["signal_alignment"] == "signal[t-1]_applied_to_return[t]"
    assert result["periods"] == 2
    assert result["strategy_returns"][0] == 0.0
    assert result["strategy_returns"][1] == 0.099
    assert result["execution"] == "not_simulated"


def test_backtest_rejects_misaligned_series():
    response = client.post("/research/backtest/simulate", json={
        "signals": [0, 1], "asset_returns": [0.1, 0.2, 0.3],
    })
    assert response.status_code == 422


def test_all_eight_capability_groups_are_registered(monkeypatch, tmp_path):
    ids = {item["id"] for item in client.get(
        "/platform/modules", headers=_analyst_headers(monkeypatch, tmp_path)).json()["modules"]}
    assert {"market_data_intelligence", "institutional_backtesting", "multi_agent_research",
            "portfolio_risk_intelligence", "options_intelligence", "global_macro_cross_market",
            "alternative_data_lab", "osiris_command_center"} <= ids


def test_agent_proposal_is_read_only_and_approval_gated():
    response = client.post("/platform/agents/propose-research", json={
        "objective": "Review volatility regime", "roles": ["options", "skeptic"]})
    assert response.status_code == 200
    assert response.json()["permissions"] == "read_only_research"
    assert response.json()["human_approval_required"] is True
    assert response.json()["risk_gate_bypass"] is False


def test_command_center_never_claims_live_connectivity(monkeypatch, tmp_path):
    response = client.get("/platform/command-center",
                          headers=_analyst_headers(monkeypatch, tmp_path))
    assert response.status_code == 200
    assert response.json()["broker_connected"] is False
    assert response.json()["order_routing_enabled"] is False


def test_options_surface_duplicate_is_reported():
    p = {"strike": 100, "days_to_expiry": 30, "implied_volatility": 0.2}
    response = client.post("/research/options/surface-audit", json=[p, p])
    assert response.status_code == 200
    assert response.json()["issues"][0]["code"] == "duplicate_expiry_strike"


def test_advanced_systems_9_to_20_api_contracts(monkeypatch, tmp_path):
    assert len(client.get("/platform/modules", headers=_analyst_headers(monkeypatch, tmp_path)).json()["modules"]) == 107
    book=client.post("/research/microstructure/order-book",json={"bids":[{"price":99,"quantity":10}],"asks":[{"price":101,"quantity":8}]})
    assert book.status_code == 200 and book.json()["spread_bps"] > 0
    sim=client.post("/research/execution/simulate",json={"quantity":10,"arrival_price":100,"fills":[{"quantity":4,"price":101}]})
    assert sim.status_code == 200 and sim.json()["live_execution"] is False
    gov=client.post("/research/models/governance",json={"reference":[0,1,2],"current":[10,11,12],"threshold":1})
    assert gov.status_code == 200 and gov.json()["deployment_authorized"] is False
    graph=client.post("/research/knowledge-graph/audit",json={"nodes":[{"id":"a"}],"edges":[{"source":"a","target":"b","relation":"owns"}]})
    assert graph.status_code == 200 and graph.json()["integrity"] == "degraded"
    strat=client.post("/research/strategies/discover",json={"signals":[[0,1,1,0]],"returns":[0,.01,-.02,.03]})
    assert strat.status_code == 200 and strat.json()["out_of_sample_validated"] is False
    regime=client.post("/research/regime/change-point",json={"values":[0,0,0,0,2,2,2,2],"window":4})
    assert regime.status_code == 200 and regime.json()["change_flag"] is True
    mc=client.post("/research/scenarios/monte-carlo",json={"mean_return":.001,"volatility":.02,"paths":100})
    assert mc.status_code == 200 and mc.json()["forecast_or_guarantee"] is False
    news=client.post("/research/news/audit",json={"items":[{"source":"wire","published_at":"2026-01-01T00:00:00Z","event_time":"2026-01-01T00:00:00Z","headline":"sample","sentiment":.2}]})
    assert news.status_code == 200 and news.json()["sentiment_is_signal"] is False
    sec=client.post("/platform/security/policy-audit",json={"permissions":[{"role":"bot","permissions":["approve_release"]}]})
    assert sec.status_code == 200 and sec.json()["status"] == "review_required"
    attr=client.post("/research/portfolio/attribution",json={"asset_returns":{"A":[.1,.2],"B":[0,.1]},"weights":{"A":.5,"B":.5}})
    assert attr.status_code == 200 and attr.json()["weight_sum"] == 1
    plan=client.post("/platform/compute/plan",json={"tasks":10,"workers":3})
    assert plan.status_code == 200 and plan.json()["tasks_per_worker_ceiling"] == 4
    incident=client.post("/platform/incidents/assess",json={"checks":[{"component":"feed","status":"down","critical":True}]})
    assert incident.status_code == 200 and incident.json()["new_risk_allowed"] is False

def test_phase13_data_to_risk_pipeline_allows_only_fresh_pit_data_and_clean_risk():
    import uuid
    dataset = "phase13-" + uuid.uuid4().hex
    record = {
        "symbol": "ABC", "record_key": "abc-1",
        "event_time": "2026-11-02T20:00:00Z",
        "available_at": "2026-11-02T20:00:01Z", "close": 100,
    }
    ingest = client.post("/data/market/batch-ingest", json={
        "provider": "test-operator-declared", "dataset": dataset,
        "license_status": "authorized", "records": [record],
    })
    assert ingest.status_code == 200
    payload = {
        "dataset": dataset, "as_of": "2026-11-02T20:00:10Z",
        "max_age_seconds": 30,
        "positions": [{"asset": "ABC", "market_value": 40, "nav": 100},
                      {"asset": "XYZ", "market_value": 30, "nav": 100}],
        "max_gross_exposure": 1.0, "max_single_name_weight": 0.5,
        "current_drawdown": 0.02, "max_drawdown": 0.2,
    }
    result = client.post("/platform/integration/data-to-risk", json=payload)
    assert result.status_code == 200
    body = result.json()
    assert body["status"] == "within_limits"
    assert body["point_in_time"]["status"] == "fresh"
    assert body["new_risk_allowed"] is True
    assert body["live_execution_enabled"] is False


def test_phase13_data_to_risk_pipeline_fails_closed_on_missing_or_stale_data():
    import uuid
    dataset = "phase13-empty-" + uuid.uuid4().hex
    payload = {
        "dataset": dataset, "as_of": "2026-11-02T20:00:10Z",
        "max_age_seconds": 30,
        "positions": [{"asset": "ABC", "market_value": 40, "nav": 100}],
        "max_gross_exposure": 1.0, "max_single_name_weight": 0.5,
        "current_drawdown": 0.02, "max_drawdown": 0.2,
    }
    missing = client.post("/platform/integration/data-to-risk", json=payload)
    assert missing.status_code == 200
    assert missing.json()["point_in_time"]["status"] == "missing"
    assert missing.json()["new_risk_allowed"] is False

    payload["dataset"] = "phase13-stale-" + uuid.uuid4().hex
    record = {
        "symbol": "ABC", "record_key": "old-1",
        "event_time": "2026-11-02T19:00:00Z",
        "available_at": "2026-11-02T19:00:01Z", "close": 99,
    }
    ingest = client.post("/data/market/batch-ingest", json={
        "provider": "test-operator-declared", "dataset": payload["dataset"],
        "license_status": "authorized", "records": [record],
    })
    assert ingest.status_code == 200
    stale = client.post("/platform/integration/data-to-risk", json=payload)
    assert stale.status_code == 200
    assert stale.json()["point_in_time"]["status"] == "stale"
    assert stale.json()["new_risk_allowed"] is False


def test_phase13_data_to_risk_pipeline_blocks_portfolio_breach():
    import uuid
    dataset = "phase13-risk-" + uuid.uuid4().hex
    record = {
        "symbol": "ABC", "record_key": "risk-1",
        "event_time": "2026-11-02T20:00:00Z",
        "available_at": "2026-11-02T20:00:01Z", "close": 100,
    }
    client.post("/data/market/batch-ingest", json={
        "provider": "test-operator-declared", "dataset": dataset,
        "license_status": "authorized", "records": [record],
    })
    payload = {
        "dataset": dataset, "as_of": "2026-11-02T20:00:10Z",
        "max_age_seconds": 30,
        "positions": [{"asset": "ABC", "market_value": 80, "nav": 100}],
        "max_gross_exposure": 0.7, "max_single_name_weight": 0.9,
        "current_drawdown": 0.02, "max_drawdown": 0.2,
    }
    result = client.post("/platform/integration/data-to-risk", json=payload)
    assert result.status_code == 200
    assert result.json()["new_risk_allowed"] is False
    assert "gross_exposure_limit" in result.json()["portfolio_risk"]["breaches"]


def test_phase14_data_quality_audit_detects_duplicates_and_stale_data():
    payload = {
        "as_of": "2026-11-02T20:00:00Z", "max_age_seconds": 30,
        "observations": [
            {"record_key": "x", "event_time": "2026-11-02T19:59:00Z", "available_at": "2026-11-02T19:59:01Z"},
            {"record_key": "x", "event_time": "2026-11-02T19:59:00Z", "available_at": "2026-11-02T19:59:01Z"},
        ],
    }
    result = client.post("/platform/operations/data-quality-audit", json=payload)
    assert result.status_code == 200
    body = result.json()
    assert body["status"] == "blocked"
    assert "duplicate_record_key" in body["issue_codes"]
    assert "stale_event_data" in body["issue_codes"]
    assert body["new_risk_allowed"] is False


def test_phase14_data_quality_audit_passes_clean_fresh_data():
    result = client.post("/platform/operations/data-quality-audit", json={
        "as_of": "2026-11-02T20:00:10Z", "max_age_seconds": 30,
        "observations": [{"record_key": "x", "event_time": "2026-11-02T20:00:00Z",
                          "available_at": "2026-11-02T20:00:01Z"}],
    })
    assert result.status_code == 200
    assert result.json()["new_risk_allowed"] is True


def test_phase14_recovery_gate_requires_all_gates_and_manual_approval():
    payload = {
        "service_checks": [{"service": "api", "healthy": True},
                           {"service": "store", "healthy": True}],
        "data_quality_pass": True, "risk_reconciled": True,
        "manual_approval": False, "consecutive_healthy_checks": 5,
        "required_healthy_checks": 3,
    }
    blocked = client.post("/platform/operations/recovery-gate", json=payload)
    assert blocked.status_code == 200
    assert blocked.json()["new_risk_allowed"] is False
    payload["manual_approval"] = True
    allowed = client.post("/platform/operations/recovery-gate", json=payload)
    assert allowed.status_code == 200
    assert allowed.json()["new_risk_allowed"] is True
    assert allowed.json()["live_execution_enabled"] is False


def test_phase14_recovery_gate_blocks_unhealthy_service_and_short_window():
    result = client.post("/platform/operations/recovery-gate", json={
        "service_checks": [{"service": "api", "healthy": False}],
        "data_quality_pass": True, "risk_reconciled": True,
        "manual_approval": True, "consecutive_healthy_checks": 1,
        "required_healthy_checks": 3,
    })
    assert result.status_code == 200
    body = result.json()
    assert body["new_risk_allowed"] is False
    assert body["unhealthy_services"] == ["api"]
