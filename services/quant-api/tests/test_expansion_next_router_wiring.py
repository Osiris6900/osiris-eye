"""#728 expansion-next router wiring: gated RBAC + validate-experiment.

Every expansion primitive is reachable only under /research-lab/gated/
(read_research): viewer is 403 before validation, unknown/missing tokens
401, unconfigured auth 503, analyst allowed.  Validation rejects
unknown/missing fields, bool/NaN/string numbers, padded identifiers,
vacuous inputs and oversized lists; domain verdicts (denied capability,
budget exceeded, arbitrage found) stay 200 fail-closed.  Paper-only:
live_trading_authorized is false on every response, nothing promotes,
routes, connects, or records.
"""
import json
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.research_lab import registry
from osiris_api.research_lab.router import router as research_router

TOKENS = {"viewer": "fixture-viewer-token",
          "analyst": "fixture-analyst-token"}
VIEWER = {"Authorization": f"Bearer {TOKENS['viewer']}"}
ANALYST = {"Authorization": f"Bearer {TOKENS['analyst']}"}

_CHAMP = [1.0 + (i % 3) * 0.01 for i in range(60)]
_BETTER = [c - 0.2 for c in _CHAMP]
_CHAIN = [{"strike": 90, "call": 12, "put": 2},
          {"strike": 100, "call": 6, "put": 6},
          {"strike": 110, "call": 2, "put": 12}]
_VENUES = [
    {"name": "live-venue", "mode": "live",
     "capabilities": {"market_data": True, "paper_orders": True}},
    {"name": "sandbox-b", "mode": "sandbox",
     "capabilities": {"market_data": True, "paper_orders": True,
                      "options_research": True}},
    {"name": "sandbox-a", "mode": "paper",
     "capabilities": {"market_data": True, "paper_orders": False}}]
_PARTS = [{"id": "p1", "plain": [1, 2], "masked": [6, -1]},
          {"id": "p2", "plain": [3, 4], "masked": [-2, 7]}]

_VALIDATE_OK = {
    "config": {"window": 20, "model": "challenger-v2"},
    "n_samples": 20, "n_splits": 4, "label_horizon": 2, "embargo": 1,
    "selected_sharpe": 3.0, "trial_sharpes": [0.0, 0.1, -0.1],
    "n_observations": 1000, "skew": 0.0, "kurtosis": 3.0,
    "champion_losses": _CHAMP, "challenger_losses": _BETTER,
    "min_observations": 30, "min_deflated_sharpe": 0.95,
}


def _cases():
    return [
        ("/research-lab/gated/expansion/purged-kfold-splits",
         {"n_samples": 20, "n_splits": 4, "label_horizon": 2,
          "embargo": 1}),
        ("/research-lab/gated/expansion/deflated-sharpe",
         {"selected_sharpe": 3.0, "trial_sharpes": [0.0, 0.1, -0.1],
          "n_observations": 1000, "skew": 0.0, "kurtosis": 3.0}),
        ("/research-lab/gated/expansion/champion-challenger-shadow",
         {"champion_losses": _CHAMP, "challenger_losses": _BETTER,
          "min_observations": 30}),
        ("/research-lab/gated/expansion/portfolio-risk-contributions",
         {"labels": ["A", "B"], "weights": [0.5, 0.5],
          "covariance": [[0.04, 0.0], [0.0, 0.01]]}),
        ("/research-lab/gated/expansion/rebalance-plan",
         {"current": {"A": 0.6, "B": 0.4}, "target": {"A": 0.5, "B": 0.5},
          "band": 0.02, "cost_bps": 10, "portfolio_value": 1000}),
        ("/research-lab/gated/expansion/options-chain-arbitrage",
         {"quotes": _CHAIN, "spot": 100, "rate": 0.0, "years": 1.0,
          "dividend_yield": 0.0, "tolerance": 1e-6}),
        ("/research-lab/gated/expansion/futures-basis-roll",
         {"spot": 100, "front_price": 102, "front_days": 365,
          "rate": 0.02, "dividend_yield": 0.0, "next_price": 103,
          "next_days": 730}),
        ("/research-lab/gated/expansion/sandbox-capability-negotiation",
         {"venues": _VENUES,
          "requested": ["market_data", "options_research"]}),
        ("/research-lab/gated/expansion/dp-budget-accountant",
         {"rounds": [{"epsilon": 0.4, "delta": 1e-5}, {"epsilon": 0.4}],
          "epsilon_budget": 1.0, "delta_budget": 1e-4}),
        ("/research-lab/gated/expansion/gaussian-mechanism-sigma",
         {"sensitivity": 1.0, "epsilon": 0.5, "delta": 1e-5}),
        ("/research-lab/gated/expansion/secure-aggregation-check",
         {"participants": _PARTS, "expected_ids": ["p1", "p2"],
          "tolerance": 1e-9, "synthetic_harness": True}),
        ("/research-lab/gated/expansion/causal-sensitivity-evalue",
         {"risk_ratio": 2.0, "ci_limit": 1.5}),
        ("/research-lab/gated/expansion/adversarial-trace-fuzz",
         {"seed": 7, "trials": 50, "max_exposure": 1000.0}),
        ("/research-lab/gated/validate-experiment", dict(_VALIDATE_OK)),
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


def test_analyst_allowed_every_expansion_route(client):
    for path, payload in _cases():
        response = client.post(path, json=payload, headers=ANALYST)
        assert response.status_code == 200, (path, response.text)
        body = response.json()
        assert body["ok"] is True, (path, body)
        assert body["live_trading_authorized"] is False, path
        assert body["live_execution"] is False, path
        assert TOKENS["analyst"] not in response.text, path


def test_expansion_verdicts_are_the_primitives(client):
    def post(path, payload):
        response = client.post(path, json=payload, headers=ANALYST)
        assert response.status_code == 200, (path, response.text)
        return response.json()

    splits = post("/research-lab/gated/expansion/purged-kfold-splits",
                  {"n_samples": 20, "n_splits": 4, "label_horizon": 2,
                   "embargo": 1})
    assert splits["splits"][1]["test"] == [5, 6, 7, 8, 9]
    assert splits["splits"][1]["train"] == [0, 1, 2] + list(range(11, 20))
    shadow = post(
        "/research-lab/gated/expansion/champion-challenger-shadow",
        {"champion_losses": _CHAMP, "challenger_losses": _BETTER,
         "min_observations": 30})
    assert shadow["verdict"] == "challenger_eligible_for_human_review"
    assert shadow["promoted"] is False
    rebalance = post("/research-lab/gated/expansion/rebalance-plan",
                     {"current": {"A": 0.6, "B": 0.4},
                      "target": {"A": 0.5, "B": 0.5}, "band": 0.02,
                      "cost_bps": 10, "portfolio_value": 1000})
    assert rebalance["routed"] is False
    sandbox = post(
        "/research-lab/gated/expansion/sandbox-capability-negotiation",
        {"venues": _VENUES,
         "requested": ["market_data", "options_research"]})
    assert sandbox["selected"] == "sandbox-b"
    assert sandbox["routed"] is False and sandbox["connected"] is False
    aggregate = post(
        "/research-lab/gated/expansion/secure-aggregation-check",
        {"participants": _PARTS, "expected_ids": ["p1", "p2"],
         "tolerance": 1e-9, "synthetic_harness": True})
    assert aggregate["aggregate"] == [4.0, 6.0]
    fuzz = post("/research-lab/gated/expansion/adversarial-trace-fuzz",
                {"seed": 7, "trials": 50, "max_exposure": 1000.0})
    assert fuzz["verdict"] == "oracle_properties_held"


@pytest.mark.parametrize("path,payload", _cases(),
                         ids=[p for p, _ in _cases()])
def test_viewer_denied_every_expansion_route(client, path, payload):
    response = client.post(path, json=payload, headers=VIEWER)
    assert response.status_code == 403, (path, response.text)
    assert response.json() == {"detail": "permission_denied"}


def test_viewer_denied_before_validation_no_schema_leak(client):
    for path, _ in _cases():
        for payload in ({}, {"bogus": True}):
            response = client.post(path, json=payload, headers=VIEWER)
            assert response.status_code == 403, (path, response.text)
            assert "missing_fields" not in response.text
            assert "unknown_fields" not in response.text


def test_missing_unknown_token_401_and_unconfigured_503(client,
                                                         monkeypatch):
    path, payload = _cases()[0]
    assert client.post(path, json=payload).status_code == 401
    bad = {"Authorization": "Bearer not-a-real-token"}
    assert client.post(path, json=payload, headers=bad).status_code == 401
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS")
    assert client.post(path, json=payload,
                       headers=ANALYST).status_code == 503
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", "{not json")
    assert client.post(path, json=payload,
                       headers=ANALYST).status_code == 503


@pytest.mark.parametrize("path,payload", [
    # Missing explicit threshold / unknown typo'd field.
    ("/research-lab/gated/expansion/rebalance-plan",
     {"current": {"A": 1.0}, "target": {"A": 1.0}, "cost_bps": 10,
      "portfolio_value": 1000}),
    ("/research-lab/gated/expansion/dp-budget-accountant",
     {"rounds": [{"epsilon": 0.4}], "epsilon_budget": 1.0,
      "delta_budget": 1e-4, "budget": 2.0}),
    ("/research-lab/gated/validate-experiment",
     {k: v for k, v in _VALIDATE_OK.items()
      if k != "min_deflated_sharpe"}),
    # Bool / string numbers must not coerce.
    ("/research-lab/gated/expansion/purged-kfold-splits",
     {"n_samples": True, "n_splits": 4, "label_horizon": 2, "embargo": 1}),
    ("/research-lab/gated/expansion/deflated-sharpe",
     {"selected_sharpe": "3.0", "trial_sharpes": [0.0, 0.1],
      "n_observations": 1000, "skew": 0.0, "kurtosis": 3.0}),
    ("/research-lab/gated/expansion/champion-challenger-shadow",
     {"champion_losses": ["1.0"], "challenger_losses": [0.8],
      "min_observations": 2}),
    ("/research-lab/gated/expansion/portfolio-risk-contributions",
     {"labels": ["A"], "weights": [1.0], "covariance": [["0.04"]]}),
    ("/research-lab/gated/expansion/gaussian-mechanism-sigma",
     {"sensitivity": 1.0, "epsilon": True, "delta": 1e-5}),
    # Padded identifiers.
    ("/research-lab/gated/expansion/portfolio-risk-contributions",
     {"labels": [" A"], "weights": [1.0], "covariance": [[0.04]]}),
    ("/research-lab/gated/expansion/sandbox-capability-negotiation",
     {"venues": _VENUES, "requested": [" market_data"]}),
    ("/research-lab/gated/expansion/secure-aggregation-check",
     {"participants": _PARTS, "expected_ids": [" p1", "p2"],
      "tolerance": 1e-9, "synthetic_harness": True}),
    # Vacuous inputs must not produce passing verdicts.
    ("/research-lab/gated/expansion/deflated-sharpe",
     {"selected_sharpe": 3.0, "trial_sharpes": [],
      "n_observations": 1000, "skew": 0.0, "kurtosis": 3.0}),
    ("/research-lab/gated/expansion/dp-budget-accountant",
     {"rounds": [], "epsilon_budget": 1.0, "delta_budget": 1e-4}),
    ("/research-lab/gated/expansion/options-chain-arbitrage",
     {"quotes": [], "spot": 100, "rate": 0.0, "years": 1.0,
      "dividend_yield": 0.0, "tolerance": 1e-6}),
    ("/research-lab/gated/expansion/sandbox-capability-negotiation",
     {"venues": [], "requested": ["market_data"]}),
    # Caps.
    ("/research-lab/gated/expansion/purged-kfold-splits",
     {"n_samples": 100000, "n_splits": 4, "label_horizon": 2,
      "embargo": 1}),
    ("/research-lab/gated/expansion/adversarial-trace-fuzz",
     {"seed": 7, "trials": 100000, "max_exposure": 1000.0}),
    ("/research-lab/gated/expansion/portfolio-risk-contributions",
     {"labels": [f"A{i}" for i in range(101)],
      "weights": [1.0], "covariance": [[0.04]]}),
    # Malformed nested objects.
    ("/research-lab/gated/expansion/options-chain-arbitrage",
     {"quotes": [{"strike": 90, "call": 12, "put": 2, "iv": 0.2}],
      "spot": 100, "rate": 0.0, "years": 1.0, "dividend_yield": 0.0,
      "tolerance": 1e-6}),
    ("/research-lab/gated/expansion/sandbox-capability-negotiation",
     {"venues": [{"name": "sb", "mode": "sandbox",
                  "capabilities": {"market_data": "yes"}}],
      "requested": ["market_data"]}),
    ("/research-lab/gated/expansion/dp-budget-accountant",
     {"rounds": [{"epsilon": 0.4, "note": "x"}],
      "epsilon_budget": 1.0, "delta_budget": 1e-4}),
    ("/research-lab/gated/expansion/futures-basis-roll",
     {"spot": 100, "front_price": 102, "front_days": 365, "rate": 0.02,
      "dividend_yield": 0.0, "next_price": 103}),
    # Plain vectors are synthetic-harness only, stated explicitly.
    ("/research-lab/gated/expansion/secure-aggregation-check",
     {"participants": _PARTS, "expected_ids": ["p1", "p2"],
      "tolerance": 1e-9, "synthetic_harness": False}),
    ("/research-lab/gated/expansion/secure-aggregation-check",
     {"participants": _PARTS, "expected_ids": ["p1", "p2"],
      "tolerance": 1e-9}),
    # Threshold sanity.
    ("/research-lab/gated/validate-experiment",
     {**_VALIDATE_OK, "min_deflated_sharpe": 1.5}),
    ("/research-lab/gated/validate-experiment",
     {**_VALIDATE_OK, "config": {}}),
])
def test_expansion_validation_rejects_bypasses(client, path, payload):
    response = client.post(path, json=payload, headers=ANALYST)
    assert response.status_code == 422, (path, response.text)


@pytest.mark.parametrize("path,raw", [
    ("/research-lab/gated/expansion/deflated-sharpe",
     b'{"selected_sharpe": NaN, "trial_sharpes": [0.0, 0.1],'
     b' "n_observations": 1000, "skew": 0.0, "kurtosis": 3.0}'),
    ("/research-lab/gated/expansion/causal-sensitivity-evalue",
     b'{"risk_ratio": Infinity}'),
    ("/research-lab/gated/expansion/rebalance-plan",
     b'{"current": {"A": NaN}, "target": {"A": 1.0}, "band": 0.02,'
     b' "cost_bps": 10, "portfolio_value": 1000}'),
])
def test_expansion_nan_infinity_rejected(client, path, raw):
    response = client.post(path, content=raw, headers={
        **ANALYST, "Content-Type": "application/json"})
    assert response.status_code == 422, (path, response.text)


def test_domain_verdicts_stay_200_fail_closed(client):
    def post(path, payload):
        response = client.post(path, json=payload, headers=ANALYST)
        assert response.status_code == 200, (path, response.text)
        body = response.json()
        assert body["ok"] is False, (path, body)
        assert body["live_trading_authorized"] is False, path
        return body

    denied = post(
        "/research-lab/gated/expansion/sandbox-capability-negotiation",
        {"venues": _VENUES, "requested": ["live_orders"]})
    assert denied["verdict"] == "denied_capability_requested"
    assert denied["selected"] is None and denied["routed"] is False
    over = post("/research-lab/gated/expansion/dp-budget-accountant",
                {"rounds": [{"epsilon": 0.6}, {"epsilon": 0.6}],
                 "epsilon_budget": 1.0, "delta_budget": 1e-4})
    assert over["further_rounds_allowed"] is False
    bad_chain = [dict(q) for q in _CHAIN]
    bad_chain[1] = {"strike": 100, "call": 8, "put": 8}
    arb = post("/research-lab/gated/expansion/options-chain-arbitrage",
               {"quotes": bad_chain, "spot": 100, "rate": 0.0,
                "years": 1.0, "dividend_yield": 0.0, "tolerance": 1e-6})
    assert {v["kind"] for v in arb["violations"]} == \
        {"butterfly_convexity"}
    assert arb["executable_claim"] is False
    thin = post(
        "/research-lab/gated/expansion/champion-challenger-shadow",
        {"champion_losses": _CHAMP[:5], "challenger_losses": _BETTER[:5],
         "min_observations": 30})
    assert thin["verdict"] == "insufficient_shadow_observations"
    assert thin["promoted"] is False
    single = post("/research-lab/gated/expansion/deflated-sharpe",
                  {"selected_sharpe": 1.0, "trial_sharpes": [1.0],
                   "n_observations": 250, "skew": 0.0, "kurtosis": 3.0})
    assert single["deflated_sharpe"] is None
    dropout = post(
        "/research-lab/gated/expansion/secure-aggregation-check",
        {"participants": _PARTS[:1], "expected_ids": ["p1", "p2"],
         "tolerance": 1e-9, "synthetic_harness": True})
    assert dropout["verdict"] == "dropout_masks_do_not_cancel"


def test_validate_experiment_eligible_never_promotes_or_records(client):
    response = client.post("/research-lab/gated/validate-experiment",
                           json=dict(_VALIDATE_OK), headers=ANALYST)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["verdict"] == "eligible_for_human_review"
    assert body["failed_checks"] == []
    assert all(c["ok"] for c in body["checks"].values())
    assert body["experiment_id"] == registry.experiment_id_for(
        _VALIDATE_OK["config"])
    assert body["recorded"] is False and body["promoted"] is False
    assert body["human_approval_required"] is True
    assert body["live_trading_authorized"] is False
    # Validation recorded nothing: the id is not in the registry.
    got = client.post("/research-lab/gated/experiments/get",
                      json={"experiment_id": body["experiment_id"]},
                      headers=ANALYST)
    assert got.status_code == 404, got.text


def test_validate_experiment_not_eligible_names_failed_checks(client):
    weak = {**_VALIDATE_OK, "selected_sharpe": 0.5,
            "trial_sharpes": [((i % 21) - 10) / 20 for i in range(200)],
            "challenger_losses": [c + 0.2 for c in _CHAMP]}
    response = client.post("/research-lab/gated/validate-experiment",
                           json=weak, headers=ANALYST)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False
    assert body["verdict"] == "not_eligible"
    assert body["failed_checks"] == [
        "champion_challenger_shadow", "deflated_sharpe"]
    assert body["checks"]["purged_kfold"]["ok"] is True
    assert body["promoted"] is False and body["recorded"] is False
    assert body["live_trading_authorized"] is False
