"""Systems 14/21/22/48 gated routes: viewer 403 before validation."""
import json
import random

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app

BASE = "/api/v1/intelligence/dashboard/systems-b"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-b"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-b"}
ENDPOINTS = ["/portfolio-var", "/regime", "/monte-carlo", "/anomaly"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-b",
        "analyst": "fixture-analyst-token-b"}))
    return TestClient(app)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_viewer_403_before_validation_and_anonymous_401(client, endpoint):
    garbage = {"returns_history": {"A": [True]}}  # would 422 for analyst
    assert client.post(BASE + endpoint, json=garbage,
                       headers=VIEWER).status_code == 403
    assert client.post(BASE + endpoint, json=garbage).status_code == 401
    assert client.post(BASE + endpoint, json=garbage,
                       headers=ANALYST).status_code == 422


def test_analyst_evaluations_succeed_paper_only(client):
    rng = random.Random(3)
    history = {"A": [rng.gauss(0.001, 0.02) for _ in range(60)],
               "B": [rng.gauss(0.0005, 0.01) for _ in range(60)]}
    cases = [
        ("/portfolio-var", 14,
         {"returns_history": history, "weights": {"A": 0.6, "B": 0.4}}),
        ("/regime", 21, {"returns": history["A"] + history["B"],
                         "window": 20}),
        ("/monte-carlo", 22,
         {"mode": "block_bootstrap", "returns_history": history["A"],
          "paths": 500, "periods": 10, "seed": 2}),
        ("/anomaly", 48, {"values": [float(i % 9) for i in range(60)]}),
    ]
    for endpoint, system, payload in cases:
        response = client.post(BASE + endpoint, headers=ANALYST, json=payload)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["system"] == system
        assert body["live_trading_authorized"] is False
        assert body["paper_only"] is True
        assert body["role"] == "analyst"
        assert response.headers["cache-control"] == "no-store"
