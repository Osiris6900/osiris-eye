"""Non-gated research-lab routes must honour supplied parameters.

Regression pack for the #380-#415 batch-B audit: the original
(non-gated) routes silently ignored caller parameters that change the
verdict (shadow slippage/commission #394, TCA spread/commission/k #389,
drift bins #393, data-quality z/skew), accepted typo'd unknown fields
that the gated routes already reject with 422, crashed with a 500 on
huge JSON ints (``math.isfinite(10**400)`` OverflowError), and accepted
unbounded caller lists/maps (compliance events #383 even crashed with
RecursionError on deeply nested evidence). Paper-only throughout.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.research_lab import (
    attribution,
    capital,
    clock,
    command,
    compliance,
    health,
    iam,
    risk,
    secrets,
    shadow,
    signals,
    tca,
)
from osiris_api.research_lab.router import router as research_router

HUGE = 10 ** 400


@pytest.fixture(scope="module")
def client():
    app = FastAPI()
    app.include_router(research_router)
    return TestClient(app, raise_server_exceptions=False)


def test_shadow_route_honours_slippage_and_commission(client):
    default = client.post("/research-lab/shadow/fill", json={
        "side": "buy", "qty": 10, "price": 100})
    custom = client.post("/research-lab/shadow/fill", json={
        "side": "buy", "qty": 10, "price": 100,
        "slippage_bps": 50, "commission_bps": 20})
    assert default.status_code == custom.status_code == 200
    assert default.json()["fill_price"] == pytest.approx(100.02)
    assert custom.json()["fill_price"] == pytest.approx(100.5)
    assert custom.json()["fee"] == pytest.approx(2.01)
    assert custom.json()["live_trading_authorized"] is False


def test_tca_route_honours_spread_commission_and_k(client):
    body = {"qty": 100, "adv": 10000, "sigma": 0.02, "price": 100}
    default = client.post("/research-lab/execution/tca", json=body)
    custom = client.post("/research-lab/execution/tca", json={
        **body, "spread_bps": 100, "commission_bps": 50, "k": 1.0})
    assert default.json()["total_cost_bps"] == pytest.approx(12.0)
    assert custom.json()["total_cost_bps"] == pytest.approx(120.0)
    assert custom.json()["impact_k"] == pytest.approx(1.0)
    assert tca.estimate(100, 10000, 0.02, 100, k=1.0)["impact_bps"] \
        == pytest.approx(20.0)


def test_drift_route_honours_bins(client):
    base = [i / 10 for i in range(10)]
    cur = [0.0] * 5 + [0.9] * 5
    two = client.post("/research-lab/drift/psi",
                      json={"base": base, "cur": cur, "bins": 2})
    ten = client.post("/research-lab/drift/psi",
                      json={"base": base, "cur": cur, "bins": 10})
    assert two.json()["psi"] == pytest.approx(0.0)
    assert ten.json()["psi"] > 10
    bad = client.post("/research-lab/drift/psi",
                      json={"base": base, "cur": cur, "bins": "10"})
    assert bad.status_code == 422


@pytest.mark.parametrize("path,payload", [
    ("/research-lab/shadow/fill",
     {"side": "buy", "qty": 1, "price": 1, "slippage_bp": 5}),
    ("/research-lab/execution/tca",
     {"qty": 1, "adv": 10, "sigma": 0.1, "price": 1, "spread_bp": 5}),
    ("/research-lab/drift/psi",
     {"base": [1], "cur": [1], "bin": 2}),
    ("/research-lab/deploy/gate",
     {"current": "1.0", "target": "1.1", "pinned": True,
      "rollback_available": True, "environment": "staging",
      "kill_switch_armed": True, "canary_pass": True}),
    ("/research-lab/compliance/review",
     {"events": [{"type": "order", "ts": 1}], "jurisdictions": "IN"}),
    ("/research-lab/command/snapshot", {"modules": {"a": "ok"}, "extra": 1}),
    ("/research-lab/risk/var", {"returns": [0.01], "confidance": 0.99}),
])
def test_unknown_fields_are_422_not_silently_defaulted(client, path, payload):
    response = client.post(path, json=payload)
    assert response.status_code == 422
    assert "unknown_fields" in response.json()["detail"]


@pytest.mark.parametrize("path,payload", [
    ("/research-lab/execution/tca",
     {"qty": HUGE, "adv": 10000, "sigma": 0.02, "price": 100}),
    ("/research-lab/signals/vote",
     {"signals": [{"direction": 1, "confidence": HUGE}]}),
    ("/research-lab/portfolio/brinson",
     {"wp": {"a": HUGE}, "wb": {"a": 1}, "rp": {"a": 0.1},
      "rb": {"a": 0.1}}),
    ("/research-lab/liquidity/amihud",
     {"returns": [HUGE], "volumes": [1]}),
    ("/research-lab/shadow/fill",
     {"side": "buy", "qty": HUGE, "price": 100}),
])
def test_huge_json_int_is_422_not_500(client, path, payload):
    assert client.post(path, json=payload).status_code == 422


def test_primitives_reject_huge_ints_without_crashing():
    with pytest.raises(ValueError):
        shadow.shadow_fill("buy", HUGE, 100)
    with pytest.raises(ValueError):
        signals.resolve([{"direction": 1, "confidence": HUGE}])
    with pytest.raises(ValueError):
        health.slo_burn_rate(HUGE, HUGE, 0.99)
    rolled = health.evaluate_health([{
        "name": "a", "status": "ok", "age_seconds": HUGE,
        "max_age_seconds": 5}])
    assert rolled["overall"] == "unhealthy"
    assert rolled["healthy"] is False


def test_compliance_deep_or_oversized_evidence_flags_not_crashes(client):
    deep = 1
    for _ in range(200):  # >32 bound, below JSON codec recursion limits
        deep = [deep]
    response = client.post("/research-lab/compliance/review", json={
        "events": [{"type": "order", "ts": 1, "x": deep}],
        "jurisdiction": "IN"})
    assert response.status_code == 200
    assert response.json()["determination"] == "review_required"
    assert "invalid_input" in response.json()["flags"]

    oversized = compliance.review(
        [{"type": "order", "ts": i}
         for i in range(compliance.MAX_EVENTS + 1)], jurisdiction="IN")
    assert oversized["determination"] == "review_required"
    assert "invalid_input" in oversized["flags"]
    assert oversized["legal_review_required"] is True
    assert oversized["live_trading_authorized"] is False


def test_unbounded_caller_collections_are_bounded(client):
    assert client.post("/research-lab/command/snapshot", json={
        "modules": {f"m{i}": "ok" for i in range(10_001)}}).status_code == 422
    assert client.post("/research-lab/risk/var", json={
        "returns": [0.01] * 100_001}).status_code == 422
    with pytest.raises(ValueError):
        command.snapshot({f"m{i}": "ok" for i in range(10_001)})
    with pytest.raises(ValueError):
        risk.historical_var([0.01] * 100_001)
    with pytest.raises(ValueError):
        risk.stress({f"S{i}": 1.0 for i in range(10_001)},
                    {f"S{i}": -0.1 for i in range(10_001)})
    with pytest.raises(ValueError):
        attribution.brinson(
            {f"s{i}": 0.0 for i in range(10_001)}, {"a": 1.0},
            {}, {"a": 0.0})
    with pytest.raises(ValueError):
        capital.risk_budget(
            [{"id": f"s{i}", "risk_share": 0.0} for i in range(10_001)],
            1000.0)
    assert capital.aggregate_exposure(
        {f"S{i}": 1.0 for i in range(10_001)}, 1e9)["within_limit"] is False
    assert clock.sequence_check(
        [{"event_time": "2024-01-10T09:00:00Z"}] * 100_001)["ordered"] is False
    assert secrets.audit({}, [f"K{i}" for i in range(10_001)])[
        "fail_closed"] is True
    assert iam.can([f"r{i}" for i in range(10_001)], "admin")[
        "granted"] is False
    assert health.evaluate_health(
        [{"name": f"c{i}", "status": "ok", "age_seconds": 0,
          "max_age_seconds": 5} for i in range(10_001)])["overall"] \
        == "unknown"
