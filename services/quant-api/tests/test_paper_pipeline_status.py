"""Read-only paper pipeline status tests, including backend RBAC.

The status payload carries paper cash/positions/P&L, so the route
requires the control-plane ``research-read`` scope exactly like the
dashboard reads: anonymous 401, viewer 403, analyst 200, and 503 when
RBAC is unconfigured (fail closed, even in development).
"""
import json

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.paper_pipeline_status import record_paper_workflow

VIEWER = {"Authorization": "Bearer " + "fixture-viewer-token-pipeline"}
ANALYST = {"Authorization": "Bearer " + "fixture-analyst-token-pipeline"}
STATUS = "/paper/pipeline/status"


@pytest.fixture
def rbac(tmp_path, monkeypatch):
    """Dashboard RBAC configuration: viewer is health-only, analyst reads research."""
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-pipeline",
        "analyst": "fixture-analyst-token-pipeline",
    }))
    return TestClient(app)


def test_status_endpoint_never_claims_broker_fill(rbac):
    result = rbac.get(STATUS, headers=ANALYST)
    assert result.status_code == 200
    assert result.json()["order"] == "none"
    assert result.json()["live_trading_authorized"] is False
    assert result.headers["cache-control"] == "no-store"
    record_paper_workflow({"symbol": "BTC", "risk": {"approved_for_paper": True}})
    result = rbac.get(STATUS, headers=ANALYST)
    assert result.status_code == 200
    assert result.json()["instrument"] == "BTC"
    assert result.json()["risk"] == "pass"
    assert result.json()["order"] == "none"
    assert result.json()["feed"] == "missing"


def test_status_denies_anonymous_viewer_and_shared_token(rbac, monkeypatch):
    # Paper balances are research data: a viewer (health-only) and an
    # unauthenticated caller must not read them, even in development
    # where the shared API token is unset.
    assert rbac.get(STATUS).status_code == 401
    assert rbac.get(STATUS, headers=VIEWER).status_code == 403
    assert rbac.get(STATUS, headers={
        "Authorization": "Bearer " + "fixture-shared-api-token"}).status_code == 401
    # The shared API token is not a role: even when configured (and
    # presented correctly) it must not unlock paper balances, and the
    # role credential must keep working beside it (middleware exempt).
    monkeypatch.setenv("OSIRIS_API_TOKEN", "fixture-shared-api-token")
    assert rbac.get(STATUS, headers={
        "Authorization": "Bearer " + "fixture-shared-api-token"}).status_code == 401
    assert rbac.get(STATUS).status_code == 401
    assert rbac.get(STATUS, headers=VIEWER).status_code == 403
    assert rbac.get(STATUS, headers=ANALYST).status_code == 200


def test_status_fails_closed_when_rbac_not_configured(rbac, monkeypatch):
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS")
    assert rbac.get(STATUS, headers=ANALYST).status_code == 503
    assert rbac.get(STATUS).status_code == 503
    monkeypatch.delenv("OSIRIS_CONTROL_DB")
    assert rbac.get(STATUS, headers=ANALYST).status_code == 503


def test_status_production_requires_role_auth(rbac, monkeypatch):
    # Production no longer answers 503/200 based on the shared token:
    # the role gate decides in every environment.
    monkeypatch.setenv("OSIRIS_ENV", "production")
    assert rbac.get(STATUS).status_code == 401
    assert rbac.get(STATUS, headers=VIEWER).status_code == 403
    result = rbac.get(STATUS, headers=ANALYST)
    assert result.status_code == 200
    assert result.json()["live_trading_authorized"] is False


def test_intent_is_read_only_and_accounting_unavailable():
    from osiris_api.paper_pipeline_status import get_paper_pipeline_status
    record_paper_workflow({"symbol": "ETH", "risk": {"approved_for_paper": False}, "paper_order_intent": {"side": "BUY", "quantity": 2, "status": "BLOCKED_BY_RISK"}})
    status = get_paper_pipeline_status()
    assert status["intent"]["status"] == "BLOCKED_BY_RISK"
    assert status["positions"] is None
    assert status["cash"] is None
    assert status["pnl"] is None
    status["intent"]["status"] = "FAKE"
    assert get_paper_pipeline_status()["intent"]["status"] == "BLOCKED_BY_RISK"


def test_verified_observation_status_has_provenance_but_no_fill():
    from osiris_api.paper_pipeline_status import get_paper_pipeline_status
    record_paper_workflow({
        "symbol": "BTC", "risk": {"approved_for_paper": True},
        "paper_intent_id": "abc123",
        "paper_order_intent": {"side": "BUY", "status": "PAPER_INTENT_APPROVED"},
        "observation_provenance": {"provider": "approved-source", "event_time": "2026-11-08T00:00:00+00:00"},
    })
    result = get_paper_pipeline_status()
    assert result["feed"] == "valid"
    assert result["source"] == "verified-stored-observation"
    assert result["paper_intent_id"] == "abc123"
    assert result["order"] == "none"
    assert result["pnl"] is None
