"""Round-3 router wiring: epic/advanced primitives behind canonical RBAC.

Every gated route must deny viewer (403), unknown/missing tokens (401)
and unconfigured auth (503) before any validation or state access, and
allow analyst (read_research).  Validation rejects bool/NaN/string-number
and whitespace-padded identifiers, unknown/missing fields, and vacuous
inputs that would otherwise produce a passing verdict.
"""
import json
import os
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.research_lab import lineage
from osiris_api.research_lab.router import router as research_router

TOKENS = {"viewer": "fixture-viewer-token", "analyst": "fixture-analyst-token"}
VIEWER = {"Authorization": f"Bearer {TOKENS['viewer']}"}
ANALYST = {"Authorization": f"Bearer {TOKENS['analyst']}"}
_SUFFIX = uuid.uuid4().hex[:8]
TENANT = f"tenant-{_SUFFIX}"

_RECORDS = {
    "source": {"id": "feed-1", "timestamp": "2024-01-10T09:00:00Z"},
    "transformation": {"version": "v3", "timestamp": "2024-01-10T09:00:05Z"},
    "model": {"version": "m1", "timestamp": "2024-01-10T09:00:06Z"},
    "risk_decision": {"id": "r1", "timestamp": "2024-01-10T09:00:07Z"},
    "paper_fill": {"id": "f1", "timestamp": "2024-01-10T09:00:08Z"},
}
_CHAIN = lineage.build_chain(_RECORDS)["chain"]
_TICKS = [{"seq": i, "t": float(i), "arrival_t": float(i), "bid": 99.9,
           "ask": 100.1, "last": 100.0} for i in range(4)]


def _gated_cases(experiment_id="0" * 16):
    """(path, valid payload) for every gated route, in dependency order
    (tenancy register before its consumers)."""
    return [
        ("/research-lab/gated/adversarial/generate",
         {"scenario": "crash", "seed": 7, "ticks": 8}),
        ("/research-lab/gated/adversarial/gate",
         {"ticks": _TICKS, "max_age_seconds": 5.0, "max_spread_bps": 100.0,
          "max_jump_fraction": 0.1}),
        ("/research-lab/gated/backtest-integrity/audit",
         {"universe": [{"symbol": "AAA",
                        "member_from": "2020-01-01T00:00:00Z",
                        "member_to": None}],
          "trades": [{"symbol": "AAA", "time": "2022-01-03T10:00:00Z",
                      "fee": 1.0, "slippage": 0.5}]}),
        ("/research-lab/gated/backtest-integrity/fingerprint",
         {"config": {"window": 20}, "dataset_hash": "abc123",
          "code_version": "993a420"}),
        ("/research-lab/gated/causal/validate-spec",
         {"spec": {"treatment": "signal_on", "outcome": "ret",
                   "expected_direction": "positive",
                   "treatment_at": "2024-01-10T00:00:00Z",
                   "dataset_ref": "pit-1",
                   "falsification_plan": "placebo",
                   "confounders": [{"name": "vol",
                                    "measured_at": "2024-01-09T00:00:00Z"}]}}),
        ("/research-lab/gated/causal/estimate-effect",
         {"treated": [10, 11, 12, 13], "control": [0, 1, 2, 3]}),
        ("/research-lab/gated/derivatives/payoff",
         {"spot": 110.0, "strike": 100.0, "kind": "call"}),
        ("/research-lab/gated/derivatives/price-greeks",
         {"spot": 100.0, "strike": 100.0, "years": 1.0, "rate": 0.05,
          "vol": 0.2, "kind": "call"}),
        ("/research-lab/gated/derivatives/parity",
         {"spot": 100.0, "strike": 100.0, "years": 1.0, "rate": 0.05}),
        ("/research-lab/gated/derivatives/implied-vol",
         {"market_price": 10.4506, "spot": 100.0, "strike": 100.0,
          "years": 1.0, "rate": 0.05, "kind": "call"}),
        ("/research-lab/gated/federated/aggregate",
         {"updates": [{"participant": p, "vector": [1.0, 2.0]}
                      for p in ("a", "b", "c")],
          "authorized": ["a", "b", "c"], "method": "median",
          "max_norm": 10.0, "min_participants": 3}),
        ("/research-lab/gated/federated/poisoning-screen",
         {"updates": [{"participant": p, "vector": [1.0, 2.0]}
                      for p in ("a", "b", "c")],
          "max_distance": 1.0}),
        ("/research-lab/gated/health/evaluate",
         {"checks": [{"name": "api", "status": "ok", "age_seconds": 1.0,
                      "max_age_seconds": 60.0}]}),
        ("/research-lab/gated/health/slo-burn-rate",
         {"good": 999, "total": 1000, "target": 0.999}),
        ("/research-lab/gated/invariants/check-trace",
         {"events": [{"type": "order", "id": "o1", "mode": "paper",
                      "symbol": "AAA", "qty": 1, "price": 100.0}],
          "max_exposure": 1000.0}),
        ("/research-lab/gated/invariants/verify-paper-guards",
         {"max_exposure_units": 3, "max_depth": 8}),
        ("/research-lab/gated/lineage/chain/build", {"records": _RECORDS}),
        ("/research-lab/gated/lineage/chain/verify", {"chain": _CHAIN}),
        ("/research-lab/gated/tenancy/register",
         {"tenant": TENANT, "quotas": {"requests": 10}}),
        ("/research-lab/gated/tenancy/authorize",
         {"tenant": TENANT, "resource_owner": TENANT}),
        ("/research-lab/gated/tenancy/consume",
         {"tenant": TENANT, "resource": "requests", "amount": 1}),
        ("/research-lab/gated/tenancy/scoped-key",
         {"tenant": TENANT, "key": "data/file"}),
        ("/research-lab/gated/tenancy/parse-scoped-key",
         {"tenant": TENANT, "scoped_key": f"{TENANT}:data/file"}),
        ("/research-lab/gated/calendar/is-open",
         {"date": "2024-01-08", "holidays": []}),
        ("/research-lab/gated/calendar/next-business-day",
         {"date": "2024-01-05", "holidays": []}),
        ("/research-lab/gated/calendar/previous-business-day",
         {"date": "2024-01-08", "holidays": []}),
        ("/research-lab/gated/calendar/business-days-between",
         {"start": "2024-01-05", "end": "2024-01-09", "holidays": []}),
        ("/research-lab/gated/capital/aggregate-exposure",
         {"positions": {"AAA": 100.0}, "aggregate_limit": 1000.0}),
        ("/research-lab/gated/capital/drawdown-guard",
         {"equity": 90.0, "peak_equity": 100.0,
          "max_drawdown_fraction": 0.2}),
        ("/research-lab/gated/clock/skew-gate",
         {"event_time": "2024-01-10T09:00:00Z",
          "received_time": "2024-01-10T09:00:00.500Z", "max_skew_ms": 1000}),
        ("/research-lab/gated/iam/session-valid",
         {"role": "analyst", "issued_at": 1000.0, "now": 1100.0,
          "max_age_seconds": 3600.0, "mfa_verified": False}),
        ("/research-lab/gated/liquidity/book-depth", {"levels": [10.0, 5.0]}),
        ("/research-lab/gated/reconcile/replay-admit",
         {"msg_id": f"msg-{_SUFFIX}"}),
        ("/research-lab/gated/experiments/get",
         {"experiment_id": experiment_id}),
        ("/research-lab/gated/risk/stress",
         {"positions": {"AAA": 100.0}, "shocks": {"AAA": -0.1},
          "loss_limit": 50.0}),
        ("/research-lab/gated/execution/tca/square-root-impact",
         {"qty": 100.0, "adv": 10000.0, "sigma": 0.02}),
    ]


@pytest.fixture(scope="module")
def client():
    previous = os.environ.get("OSIRIS_ADMIN_TOKENS")
    os.environ["OSIRIS_ADMIN_TOKENS"] = json.dumps(TOKENS)
    app = FastAPI()
    app.include_router(research_router)
    yield TestClient(app, raise_server_exceptions=False)
    if previous is None:
        os.environ.pop("OSIRIS_ADMIN_TOKENS", None)
    else:
        os.environ["OSIRIS_ADMIN_TOKENS"] = previous


def test_analyst_allowed_every_gated_route(client):
    recorded = client.post(
        "/research-lab/experiments/record",
        json={"config": {"run": _SUFFIX}, "metrics": {"sharpe": 1.0}})
    assert recorded.status_code == 200, recorded.text
    experiment_id = recorded.json()["experiment_id"]
    for path, payload in _gated_cases(experiment_id):
        response = client.post(path, json=payload, headers=ANALYST)
        assert response.status_code == 200, (path, response.text)
        body = response.json()
        assert body["live_trading_authorized"] is False, path
        assert TOKENS["analyst"] not in response.text, path


def test_gated_experiment_get_accepts_canonical_and_legacy_ids(client):
    recorded = client.post(
        "/research-lab/experiments/record",
        json={"config": {"run": f"legacy-{_SUFFIX}"},
              "metrics": {"sharpe": 1.0}})
    assert recorded.status_code == 200, recorded.text
    body = recorded.json()
    assert len(body["experiment_id"]) == 64
    for supplied in (body["experiment_id"], body["legacy_experiment_id"]):
        response = client.post("/research-lab/gated/experiments/get",
                               json={"experiment_id": supplied},
                               headers=ANALYST)
        assert response.status_code == 200, response.text
        # Legacy lookups report the canonical full-hash ID, never the
        # truncated prefix as if it were the experiment's identity.
        assert response.json()["experiment_id"] == body["experiment_id"]
        assert response.json()["live_trading_authorized"] is False
    for supplied in ("0" * 15, "0" * 17, "0" * 63, "0" * 65,
                     "A" * 64, "g" * 16, 123):
        response = client.post("/research-lab/gated/experiments/get",
                               json={"experiment_id": supplied},
                               headers=ANALYST)
        assert response.status_code == 422, (supplied, response.text)


@pytest.mark.parametrize("path,payload", _gated_cases(),
                         ids=[p for p, _ in _gated_cases()])
def test_viewer_denied_every_gated_route(client, path, payload):
    response = client.post(path, json=payload, headers=VIEWER)
    assert response.status_code == 403, (path, response.text)
    assert response.json() == {"detail": "permission_denied"}


def test_missing_and_unknown_tokens_are_401(client):
    path, payload = _gated_cases()[0]
    assert client.post(path, json=payload).status_code == 401
    bad = {"Authorization": "Bearer not-a-real-token"}
    assert client.post(path, json=payload, headers=bad).status_code == 401
    # A role name is not a credential.
    role = {"Authorization": "Bearer analyst"}
    assert client.post(path, json=payload, headers=role).status_code == 401


def test_unconfigured_auth_is_503_fail_closed(client, monkeypatch):
    path, payload = _gated_cases()[0]
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS")
    assert client.post(path, json=payload,
                       headers=ANALYST).status_code == 503
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", "{not json")
    assert client.post(path, json=payload,
                       headers=ANALYST).status_code == 503


def test_viewer_denied_before_validation_no_leak(client):
    # Even a malformed body gets 403, not a 422 describing the schema,
    # and stored records are never visible to viewer.
    response = client.post("/research-lab/gated/experiments/get",
                           json={"experiment_id": "bogus"}, headers=VIEWER)
    assert response.status_code == 403
    assert "experiment" not in response.text


@pytest.mark.parametrize("path,payload", [
    # Missing required threshold / unknown typo'd field.
    ("/research-lab/gated/clock/skew-gate",
     {"event_time": "2024-01-10T09:00:00Z",
      "received_time": "2024-01-10T09:00:00Z"}),
    ("/research-lab/gated/clock/skew-gate",
     {"event_time": "2024-01-10T09:00:00Z",
      "received_time": "2024-01-10T09:00:00Z", "max_skew": 5}),
    # Bool where a number/int belongs.
    ("/research-lab/gated/derivatives/payoff",
     {"spot": True, "strike": 100.0, "kind": "call"}),
    ("/research-lab/gated/adversarial/generate",
     {"scenario": "crash", "ticks": True}),
    ("/research-lab/gated/causal/estimate-effect",
     {"treated": [True, 2], "control": [0, 1]}),
    ("/research-lab/gated/iam/session-valid",
     {"role": "analyst", "issued_at": True, "now": 1100.0,
      "max_age_seconds": 3600.0, "mfa_verified": False}),
    ("/research-lab/gated/iam/session-valid",
     {"role": "analyst", "issued_at": 1000.0, "now": 1100.0,
      "max_age_seconds": 3600.0, "mfa_verified": "yes"}),
    # String numbers must not coerce.
    ("/research-lab/gated/liquidity/book-depth", {"levels": ["10.0"]}),
    ("/research-lab/gated/execution/tca/square-root-impact",
     {"qty": "100", "adv": 10000.0, "sigma": 0.02}),
    ("/research-lab/gated/causal/estimate-effect",
     {"treated": ["10", 11], "control": [0, 1]}),
    # Whitespace-padded identifiers / enums.
    ("/research-lab/gated/adversarial/generate", {"scenario": " crash"}),
    ("/research-lab/gated/derivatives/payoff",
     {"spot": 110.0, "strike": 100.0, "kind": " call"}),
    ("/research-lab/gated/reconcile/replay-admit", {"msg_id": " msg-1 "}),
    ("/research-lab/gated/reconcile/replay-admit", {"msg_id": "   "}),
    ("/research-lab/gated/capital/aggregate-exposure",
     {"positions": {" AAA": 100.0}, "aggregate_limit": 1000.0}),
    ("/research-lab/gated/backtest-integrity/fingerprint",
     {"config": {"w": 1}, "dataset_hash": " abc", "code_version": "v1"}),
    ("/research-lab/gated/calendar/is-open",
     {"date": " 2024-01-08", "holidays": []}),
    ("/research-lab/gated/calendar/is-open",
     {"date": "2024-02-30", "holidays": []}),
    # Vacuous inputs must not produce passing verdicts.
    ("/research-lab/gated/invariants/check-trace",
     {"events": [], "max_exposure": 1000.0}),
    ("/research-lab/gated/backtest-integrity/audit",
     {"universe": [{"symbol": "AAA",
                    "member_from": "2020-01-01T00:00:00Z",
                    "member_to": None}], "trades": []}),
    ("/research-lab/gated/capital/aggregate-exposure",
     {"positions": {}, "aggregate_limit": 1000.0}),
    ("/research-lab/gated/liquidity/book-depth", {"levels": []}),
    ("/research-lab/gated/adversarial/gate",
     {"ticks": [], "max_age_seconds": 5.0, "max_spread_bps": 100.0,
      "max_jump_fraction": 0.1}),
    # Caps.
    ("/research-lab/gated/adversarial/generate",
     {"scenario": "crash", "ticks": 100000}),
    ("/research-lab/gated/invariants/verify-paper-guards",
     {"max_exposure_units": 3, "max_depth": 10000}),
    ("/research-lab/gated/causal/estimate-effect",
     {"treated": [1, 2], "control": [0, 1], "permutations": 10**9}),
])
def test_gated_validation_rejects_bypasses(client, path, payload):
    response = client.post(path, json=payload, headers=ANALYST)
    assert response.status_code == 422, (path, response.text)


@pytest.mark.parametrize("path,raw", [
    ("/research-lab/gated/derivatives/payoff",
     b'{"spot": NaN, "strike": 100.0, "kind": "call"}'),
    ("/research-lab/gated/derivatives/price-greeks",
     b'{"spot": 100.0, "strike": 100.0, "years": 1.0, "rate": 0.05,'
     b' "vol": Infinity, "kind": "call"}'),
    ("/research-lab/gated/backtest-integrity/fingerprint",
     b'{"config": {"w": NaN}, "dataset_hash": "abc",'
     b' "code_version": "v1"}'),
    ("/research-lab/gated/capital/aggregate-exposure",
     b'{"positions": {"AAA": NaN}, "aggregate_limit": 1000.0}'),
    ("/research-lab/gated/health/slo-burn-rate",
     b'{"good": NaN, "total": 1000, "target": 0.999}'),
])
def test_gated_nan_infinity_rejected(client, path, raw):
    response = client.post(path, content=raw, headers={
        **ANALYST, "Content-Type": "application/json"})
    assert response.status_code == 422, (path, response.text)


def test_existing_routes_string_numbers_no_longer_coerce(client):
    for path, payload in [
        ("/research-lab/liquidity/amihud",
         {"returns": ["0.01"], "volumes": [100.0]}),
        ("/research-lab/drift/psi", {"base": ["1.0", 2.0], "cur": [1.0, 2.0]}),
        ("/research-lab/execution/tca",
         {"qty": "100", "adv": 10000.0, "sigma": 0.02, "price": 100.0}),
        ("/research-lab/signals/vote",
         {"signals": [{"direction": 1, "confidence": "0.9"}]}),
        ("/research-lab/portfolio/brinson",
         {"wp": {"A": "1.0"}, "wb": {"A": 1.0}, "rp": {"A": 0.1},
          "rb": {"A": 0.1}}),
    ]:
        response = client.post(path, json=payload)
        assert response.status_code == 422, (path, response.text)


def test_main_app_gated_rbac_and_original_token_contract(monkeypatch):
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(TOKENS))
    monkeypatch.setenv("OSIRIS_API_TOKEN", "fixture-api-token")
    from osiris_api.main import app
    main_client = TestClient(app, raise_server_exceptions=False)
    path, payload = _gated_cases()[6]  # derivatives/payoff
    # Gated route: per-role RBAC is the gate, API token not required.
    assert main_client.post(path, json=payload,
                            headers=ANALYST).status_code == 200
    assert main_client.post(path, json=payload,
                            headers=VIEWER).status_code == 403
    assert main_client.post(
        path, json=payload,
        headers={"Authorization": "Bearer fixture-api-token"}
    ).status_code == 401
    # Original route keeps the single-token contract unchanged.
    assert main_client.post("/research-lab/clock/evaluate",
                            json={"offset_ms": 10},
                            headers=ANALYST).status_code == 401
    assert main_client.post(
        "/research-lab/clock/evaluate", json={"offset_ms": 10},
        headers={"Authorization": "Bearer fixture-api-token"}
    ).status_code == 200


def test_gated_experiment_get_accepts_canonical_and_legacy_ids(client):
    recorded = client.post(
        "/research-lab/experiments/record",
        json={"config": {"run": f"ids-{_SUFFIX}"},
              "metrics": {"sharpe": 2.0}})
    assert recorded.status_code == 200, recorded.text
    body = recorded.json()
    # Canonical v2 ID is the full SHA-256; gated get must accept the ID
    # record returns, plus the unambiguous 16-char legacy prefix.
    assert len(body["experiment_id"]) == 64
    for eid in (body["experiment_id"], body["legacy_experiment_id"]):
        response = client.post("/research-lab/gated/experiments/get",
                               json={"experiment_id": eid}, headers=ANALYST)
        assert response.status_code == 200, (eid, response.text)
        assert response.json()["metrics"] == {"sharpe": 2.0}
    for eid in ("0" * 15, "0" * 17, "0" * 63, "0" * 65, "Z" * 64, 123):
        response = client.post("/research-lab/gated/experiments/get",
                               json={"experiment_id": eid}, headers=ANALYST)
        assert response.status_code == 422, (eid, response.text)
