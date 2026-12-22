"""Slice C: 70-system dashboard status + #61/#63/#64 primitives, RBAC gated."""
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.module_registry import MODULES
from osiris_api.systems_status import (
    clear_runs,
    evaluate_capacity,
    evaluate_safe_model_deployment,
    evaluate_venue_intelligence,
    record_run,
    systems_status,
)

BASE = "/api/v1/intelligence/dashboard"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-c"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-c"}


@pytest.fixture(autouse=True)
def _clean_runs():
    clear_runs()
    yield
    clear_runs()


@pytest.fixture
def rbac(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-c",
        "analyst": "fixture-analyst-token-c",
    }))
    return TestClient(app)


def test_status_covers_expected_70_and_never_fabricates_health():
    payload = systems_status()
    assert payload["expected_systems"] == 70
    assert payload["total_systems"] == len(MODULES) >= 70
    assert payload["coverage_met"] is True
    assert len(payload["systems"]) == payload["total_systems"]
    assert payload["live_trading_authorized"] is False
    assert payload["execution_enabled"] is False
    # No run recorded yet: every system is honestly unknown.
    assert payload["by_health"]["unknown"] == payload["total_systems"]
    assert all(s["last_run"] is None for s in payload["systems"])


def test_record_run_is_earned_and_validated():
    at = datetime(2026, 12, 23, tzinfo=timezone.utc)
    record_run("risk", "healthy", at=at)
    row = next(s for s in systems_status()["systems"] if s["id"] == "risk")
    assert row["health"] == "healthy"
    assert row["last_run"] == at.isoformat()
    with pytest.raises(ValueError):
        record_run("not_a_system", "healthy")
    with pytest.raises(ValueError):
        record_run("risk", "unknown")
    with pytest.raises(ValueError):
        record_run("risk", "healthy", at=datetime(2026, 12, 23))


def test_venue_intelligence_ranks_and_fails_closed():
    result = evaluate_venue_intelligence([
        {"venue": "slow", "spread_bps": 2, "fee_bps": 1, "latency_ms": 500,
         "depth_quantity": 10, "quote_age_seconds": 1},
        {"venue": "fast", "spread_bps": 3, "fee_bps": 1, "latency_ms": 10,
         "depth_quantity": 10, "quote_age_seconds": 1},
        {"venue": "stale", "spread_bps": 0.1, "latency_ms": 1,
         "depth_quantity": 10, "quote_age_seconds": 3600},
        {"venue": "empty", "spread_bps": 0.1, "latency_ms": 1,
         "depth_quantity": 0, "quote_age_seconds": 1},
    ])
    assert result["system"] == 63
    assert result["ranked_eligible_venues"] == ["fast", "slow"]
    assert result["best_venue"] == "fast"
    assert result["routing_authorized"] is False
    assert result["live_trading_authorized"] is False
    with pytest.raises(ValueError):
        evaluate_venue_intelligence([])
    with pytest.raises(ValueError):
        evaluate_venue_intelligence([{"venue": "x", "spread_bps": float("nan"),
                                      "latency_ms": 1, "depth_quantity": 1,
                                      "quote_age_seconds": 0}])


def test_capacity_flags_crowding():
    result = evaluate_capacity([
        {"asset": "LIQUID", "quantity": 100, "adv_quantity": 100000},
        {"asset": "THIN", "quantity": 100000, "adv_quantity": 1000},
        {"asset": "NOADV", "quantity": 10, "adv_quantity": 0},
    ])
    assert result["system"] == 64
    assert result["crowded_assets"] == ["THIN", "NOADV"]
    assert result["capacity_gate"] == "review_required"
    assert result["capacity_is_calibrated"] is False
    assert result["live_trading_authorized"] is False


def test_safe_model_deployment_gate_fails_closed():
    green = {"shadow_period_complete": True,
             "performance_within_tolerance": True,
             "drift_within_limit": True, "risk_checks_pass": True,
             "human_approval": True, "rollback_plan_present": True,
             "canary_fraction": 0.05}
    result = evaluate_safe_model_deployment(green)
    assert result["system"] == 61
    assert result["status"] == "canary_eligible"
    assert result["production_deployment_authorized"] is False
    for broken in ({**green, "rollback_plan_present": False},
                   {**green, "canary_fraction": 0.5},
                   {**green, "human_approval": False},
                   {k: v for k, v in green.items() if k != "canary_fraction"}):
        blocked = evaluate_safe_model_deployment(broken)
        assert blocked["status"] == "blocked"
        assert blocked["failed_gates"]
        assert blocked["live_trading_authorized"] is False


def test_systems_status_endpoint_rbac(rbac):
    assert rbac.get(f"{BASE}/systems-status").status_code == 401
    assert rbac.get(f"{BASE}/systems-status", headers=VIEWER).status_code == 403
    response = rbac.get(f"{BASE}/systems-status", headers=ANALYST)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total_systems"] >= 70
    assert payload["role"] == "analyst"
    assert response.headers["cache-control"] == "no-store"


def test_primitive_endpoints_rbac_and_record_run(rbac):
    venue = {"venues": [{"venue": "v1", "spread_bps": 2, "latency_ms": 10,
                         "depth_quantity": 5, "quote_age_seconds": 1}]}
    assert rbac.post(f"{BASE}/venue-intelligence", json=venue).status_code == 401
    assert rbac.post(f"{BASE}/venue-intelligence", json=venue,
                     headers=VIEWER).status_code == 403
    ok = rbac.post(f"{BASE}/venue-intelligence", json=venue, headers=ANALYST)
    assert ok.status_code == 200, ok.text
    assert ok.json()["best_venue"] == "v1"

    capacity = rbac.post(f"{BASE}/capacity", headers=ANALYST, json={
        "positions": [{"asset": "A", "quantity": 10, "adv_quantity": 10000}]})
    assert capacity.status_code == 200, capacity.text

    gate = rbac.post(f"{BASE}/model-deployment-gate", headers=ANALYST,
                     json={"metrics": {}})
    assert gate.status_code == 200, gate.text
    assert gate.json()["status"] == "blocked"

    status = rbac.get(f"{BASE}/systems-status", headers=ANALYST).json()
    by_id = {s["id"]: s for s in status["systems"]}
    for system_id in ("execution_intelligence", "portfolio_capacity_crowding",
                      "model_deployment_rollback"):
        assert by_id[system_id]["health"] == "healthy"
        assert by_id[system_id]["last_run"] is not None

    bad = rbac.post(f"{BASE}/venue-intelligence", headers=ANALYST,
                    json={"venues": []})
    assert bad.status_code == 422
    status = rbac.get(f"{BASE}/systems-status", headers=ANALYST).json()
    row = next(s for s in status["systems"]
               if s["id"] == "execution_intelligence")
    assert row["health"] == "degraded"
