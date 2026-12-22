"""Systems 13/15/20/26/28/29/30 gated routes: viewer 403 before validation."""
import json

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app

BASE = "/api/v1/intelligence/systems-a"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-a"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-a"}
ENDPOINTS = ["/portfolio-optimization", "/stress-testing", "/factor-alpha",
             "/research-agents/run", "/feature-store/evaluate",
             "/model-drift/evaluate", "/experiment-registry/evaluate"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-a",
        "analyst": "fixture-analyst-token-a"}))
    return TestClient(app)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_viewer_403_before_validation_and_anonymous_401(client, endpoint):
    garbage = {"expected_returns": {"A": True}}  # would 422 for an analyst
    assert client.post(BASE + endpoint, json=garbage,
                       headers=VIEWER).status_code == 403
    assert client.post(BASE + endpoint, json=garbage).status_code == 401
    assert client.post(BASE + endpoint, json=garbage,
                       headers=ANALYST).status_code == 422


def test_analyst_evaluations_succeed_paper_only(client):
    history = {"A": [0.01, -0.02, 0.03, 0.0, 0.02],
               "B": [0.005, -0.01, 0.015, 0.001, 0.01]}
    response = client.post(BASE + "/portfolio-optimization", headers=ANALYST, json={
        "expected_returns": {"A": 0.1, "B": 0.02}, "returns_history": history})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["system"] == 13 and body["live_trading_authorized"] is False
    assert body["role"] == "analyst"

    response = client.post(BASE + "/factor-alpha", headers=ANALYST, json={
        "asset_returns": [0.001 + 1.5 * m for m in
                          [0.01, -0.02, 0.03, 0.005, -0.01, 0.02]],
        "factor_returns": {"market": [0.01, -0.02, 0.03, 0.005, -0.01, 0.02]}})
    assert response.status_code == 200, response.text
    assert response.json()["regression"]["betas"]["market"] == pytest.approx(1.5)
