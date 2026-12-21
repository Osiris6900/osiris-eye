"""Round-2 bug hunt: empty bodies must not produce healthy/allowed verdicts.

POST {} to /research-lab/clock/evaluate returned status=healthy with
orders_fail_closed=false (offset defaulted to 0); /reconcile/diff returned
converged=true (both states defaulted to {}); /secrets/audit returned
fail_closed=false; /strategy/transition returned allowed=true.
Prod-services defaulted operator/strategy_id to the fabricated "test".
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.prod_services.router import router as prod_router
from osiris_api.research_lab.router import router as research_router


@pytest.fixture(scope="module")
def client():
    app = FastAPI()
    app.include_router(research_router)
    app.include_router(prod_router)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("path", [
    "/research-lab/clock/evaluate",
    "/research-lab/reconcile/diff",
    "/research-lab/secrets/audit",
    "/research-lab/strategy/transition",
    "/research-lab/experiments/record",
    "/research-lab/shadow/fill",
    "/research-lab/risk/var",
    "/prod-services/reconcile/run",
    "/prod-services/experiments/record",
    "/prod-services/signals/route",
])
def test_empty_body_is_422_not_a_verdict(client, path):
    response = client.post(path, json={})
    assert response.status_code == 422, (path, response.text)


def test_explicit_inputs_still_work(client):
    r = client.post("/research-lab/clock/evaluate", json={"offset_ms": 10})
    assert r.status_code == 200 and r.json()["status"] == "healthy"
    r = client.post("/research-lab/reconcile/diff",
                    json={"a": {"x": 1}, "b": {"x": 1}})
    assert r.status_code == 200 and r.json()["converged"] is True
    r = client.post("/research-lab/secrets/audit",
                    json={"env": {"A": "real-value"}, "required": ["A"]})
    assert r.status_code == 200 and r.json()["fail_closed"] is False
