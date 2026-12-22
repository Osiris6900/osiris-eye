"""Team Future #413/#414/#415 production integration: gated HTTP wiring
for institutional / platform414 / expansion_next (#728) and the remaining
#415 modules.  Every route denies viewer (403) and unknown tokens (401),
allows analyst (read_research), rejects unknown fields and bool-as-number,
and keeps live_trading_authorized=false.  Billing/live capabilities are
denied by the primitives; caller-asserted claims stay labelled unverified.
"""
import base64
import hashlib
import json
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.research_lab import distributed_training as dt
from osiris_api.research_lab import marketplace as mp
from osiris_api.research_lab.backtest_integrity import (
    reproducibility_fingerprint)
from osiris_api.research_lab.router import router as research_router

TOKENS = {"viewer": "fixture-viewer-token",
          "analyst": "fixture-analyst-token"}
VIEWER = {"Authorization": f"Bearer {TOKENS['viewer']}"}
ANALYST = {"Authorization": f"Bearer {TOKENS['analyst']}"}

_CONFIG = {"model": "ridge", "seed": 7}
_CKPT1 = dt.checkpoint_id(_CONFIG, 10, None)
_CKPT2 = dt.checkpoint_id(_CONFIG, 20, _CKPT1)
_LISTING = {
    "title": "Momentum paper strategy",
    "provenance": {"author_id": "author-1", "strategy_id": "mom-1",
                   "version": "1.0", "lineage_head_hash": "a" * 64,
                   "backtest_fingerprint": "b" * 64},
    "disclosure": {"risks": "drawdowns possible",
                   "limitations": "synthetic data only",
                   "data_sources": "public candles", "paper_only": True},
}
_LISTING_ID = mp.validate_listing(_LISTING)["listing_id"]
_BACKTEST = {"config": {"lookback": 3}, "dataset_hash": "ds-1",
             "code_version": "v1"}
_BACKTEST["expected_fingerprint"] = reproducibility_fingerprint(
    _BACKTEST["config"], "ds-1", "v1")
_FOLDS = [
    {"train_start": f"202{i}-01-01T00:00:00Z",
     "train_end": f"202{i}-06-01T00:00:00Z",
     "test_start": f"202{i}-07-01T00:00:00Z",
     "test_end": f"202{i}-12-01T00:00:00Z",
     "oos_return": 0.01 * (i + 1), "costs_included": True}
    for i in range(3)]
_JOURNAL = [{"seq": 1, "hash": "h1", "prev_hash": None},
            {"seq": 2, "hash": "h2", "prev_hash": "h1"}]


def _cases():
    """(path, valid payload) for every newly wired gated route."""
    return [
        ("/research-lab/gated/institutional/walk-forward-evidence",
         {"folds": _FOLDS, "min_folds": 3, "require_costs": True}),
        ("/research-lab/gated/institutional/model-promotion-gate",
         {"dataset_hash": "a" * 32, "model_version": "m2",
          "rollback_version": "m1", "psi": 0.05,
          "leakage_checked": True, "max_psi": 0.2}),
        ("/research-lab/gated/institutional/sor/select-venue",
         {"venues": [{"name": "sandbox-a", "mode": "sandbox",
                      "spread_bps": 4.0, "fee_bps": 1.0,
                      "latency_ms": 10.0, "available_qty": 100.0,
                      "quote_age_seconds": 1.0,
                      "max_quote_age_seconds": 5.0}],
          "side": "buy", "qty": 10.0, "client_order_id": "ord-1"}),
        ("/research-lab/gated/institutional/portfolio/"
         "constrained-allocation",
         {"weights": {"a": 0.6, "b": 0.4}, "cap": 0.5,
          "stress_losses": {"a": 0.1, "b": 0.1},
          "drawdown_budget": 0.2}),
        ("/research-lab/gated/institutional/microstructure/book-snapshot",
         {"bids": [[99.0, 10.0], [98.0, 5.0]],
          "asks": [[101.0, 8.0], [102.0, 4.0]]}),
        ("/research-lab/gated/institutional/events/audit",
         {"events": [{"source": "wire", "external_id": "e1",
                      "published_at": "2026-01-01T00:00:00Z",
                      "rights": "public", "content": "x"}],
          "signal_time": "2026-01-02T00:00:00Z"}),
        ("/research-lab/gated/institutional/journal/reconcile",
         {"local": _JOURNAL, "remote": _JOURNAL}),
        ("/research-lab/gated/institutional/dr/drill-assessment",
         {"incident_at": "2026-01-01T01:00:00Z",
          "last_good_backup_at": "2026-01-01T00:00:00Z",
          "restored_at": "2026-01-01T02:00:00Z",
          "rto_target_seconds": 7200.0, "rpo_target_seconds": 7200.0}),
        ("/research-lab/gated/institutional/security/key-rotation-status",
         {"keys": [{"key_id": "k1",
                    "created_at": "2026-01-01T00:00:00Z",
                    "status": "active"}],
          "now": "2026-01-10T00:00:00Z", "max_age_days": 30.0}),
        ("/research-lab/gated/institutional/observability/feed-freshness",
         {"feeds": [{"name": "f1",
                     "last_seen_at": "2026-01-01T00:00:50Z",
                     "max_age_seconds": 60.0}],
          "now": "2026-01-01T00:01:00Z"}),
        ("/research-lab/gated/platform/derivatives/futures-margin",
         {"qty": 2.0, "price": 100.0, "multiplier": 10.0,
          "initial_rate": 0.1, "maintenance_rate": 0.05,
          "equity": 500.0}),
        ("/research-lab/gated/platform/derivatives/expiry-settlement",
         {"qty": 2.0, "entry_price": 100.0, "settlement_price": 105.0,
          "multiplier": 10.0, "expired": True}),
        ("/research-lab/gated/platform/arbitrage/research",
         {"buy": {"price": 100.0, "ts": 10.0, "depth": 5.0},
          "sell": {"price": 101.0, "ts": 10.0, "depth": 5.0},
          "fx_rate": 1.0, "fee_bps": 0.0, "max_skew_s": 1.0,
          "qty": 1.0}),
        ("/research-lab/gated/platform/alt-data/admit",
         {"record": {"source": "s1", "provenance": "catalog-1",
                     "available_at": 10.0, "event_at": 9.0},
          "entitled_sources": ["s1"], "as_of": 10.0}),
        ("/research-lab/gated/platform/regime/label",
         {"returns": [0.001] * 10, "vol_volatile": 0.02,
          "vol_crisis": 0.05, "trend_threshold": 0.01}),
        ("/research-lab/gated/platform/regime/oos",
         {"returns": [0.001, -0.001] * 10, "window": 10}),
        ("/research-lab/gated/platform/execution/simulate",
         {"side": "buy", "qty": 5.0, "limit_price": 101.0,
          "book": [{"price": 100.0, "qty": 3.0},
                   {"price": 101.0, "qty": 4.0}],
          "queue_ahead": 0.0, "impact_bps_per_unit": 0.0,
          "cancel_before_fill": False}),
        ("/research-lab/gated/platform/iam/key-rotation-due",
         {"keys": [{"id": "k1", "created_at": 0.0}], "now": 100.0,
          "max_age_s": 1000.0}),
        ("/research-lab/gated/platform/iam/privileged-access-review",
         {"grants": [{"subject": "a", "privileged": True,
                      "last_used_at": 99.0, "reviewed_by": "b"}],
          "now": 100.0, "stale_after_s": 1000.0}),
        ("/research-lab/gated/platform/compliance/retention-report",
         {"records": [{"id": "r1", "created_at": 99.0}], "now": 100.0,
          "retention_s": 1000.0}),
        ("/research-lab/gated/platform/deploy/rollout-gate",
         {"current_pct": 5.0, "error_rate": 0.0, "max_error_rate": 0.01,
          "signed_artifact": True}),
        ("/research-lab/gated/platform/deploy/verify-artifact-manifest",
         {"files_base64": {"a.txt": base64.b64encode(b"hello").decode()},
          "manifest": {"a.txt": hashlib.sha256(b"hello").hexdigest()}}),
        ("/research-lab/gated/platform/model-governance/gate",
         {"oos_passed": True, "leakage_checked": True, "drift_psi": 0.1,
          "independent_approval": True, "max_psi": 0.25}),
        ("/research-lab/gated/expansion/backtest/purged-kfold",
         {"n_samples": 20, "n_splits": 4, "label_horizon": 1,
          "embargo": 1}),
        ("/research-lab/gated/expansion/backtest/deflated-sharpe",
         {"selected_sharpe": 1.0,
          "trial_sharpes": [0.0, 0.2, 0.5, 1.0],
          "n_observations": 100, "skew": 0.0, "kurtosis": 3.0}),
        ("/research-lab/gated/expansion/ml/champion-challenger",
         {"champion_losses": [2.0, 2.1, 1.9, 2.0, 2.2, 1.8],
          "challenger_losses": [1.0, 1.1, 0.9, 1.0, 1.2, 0.8],
          "min_observations": 5}),
        ("/research-lab/gated/expansion/portfolio/risk-contributions",
         {"labels": ["a", "b"], "weights": [0.5, 0.5],
          "covariance": [[0.04, 0.01], [0.01, 0.09]]}),
        ("/research-lab/gated/expansion/portfolio/rebalance-plan",
         {"current": {"a": 0.6, "b": 0.4},
          "target": {"a": 0.5, "b": 0.5}, "band": 0.01,
          "cost_bps": 5.0, "portfolio_value": 1000.0}),
        ("/research-lab/gated/expansion/derivatives/"
         "options-chain-arbitrage",
         {"quotes": [{"strike": 90.0, "call": 12.0, "put": 2.0},
                     {"strike": 100.0, "call": 5.0, "put": 5.0},
                     {"strike": 110.0, "call": 1.0, "put": 11.0}],
          "spot": 100.0, "rate": 0.0, "years": 1.0,
          "dividend_yield": 0.0, "tolerance": 0.01}),
        ("/research-lab/gated/expansion/derivatives/futures-basis-roll",
         {"spot": 100.0, "front_price": 101.0, "front_days": 90.0,
          "rate": 0.05, "dividend_yield": 0.0, "next_price": 102.0,
          "next_days": 180.0}),
        ("/research-lab/gated/expansion/sandbox/capability-negotiation",
         {"venues": [{"name": "v1", "mode": "sandbox",
                      "capabilities": {"market_data": True,
                                       "paper_orders": True}}],
          "requested": ["market_data", "paper_orders"]}),
        ("/research-lab/gated/expansion/federated/dp-budget",
         {"rounds": [{"epsilon": 0.1, "delta": 0.00001}],
          "epsilon_budget": 0.5, "delta_budget": 0.0001}),
        ("/research-lab/gated/expansion/federated/gaussian-sigma",
         {"sensitivity": 1.0, "epsilon": 0.5, "delta": 0.00001}),
        ("/research-lab/gated/expansion/federated/"
         "secure-aggregation-check",
         {"participants": [{"id": "a", "plain": [1.0, 2.0],
                            "masked": [3.0, 0.0]},
                           {"id": "b", "plain": [4.0, 5.0],
                            "masked": [2.0, 7.0]}],
          "expected_ids": ["a", "b"], "tolerance": 1e-9}),
        ("/research-lab/gated/expansion/causal/evalue",
         {"risk_ratio": 2.0, "ci_limit": 1.5}),
        ("/research-lab/gated/expansion/adversarial/trace-fuzz",
         {"seed": 7, "trials": 20, "max_exposure": 1000.0}),
        ("/research-lab/gated/rd/distributed/plan-run",
         {"config": _CONFIG,
          "workers": [{"id": "w1", "synthetic": True,
                       "compute_units_per_step": 2,
                       "cost_units_per_step": 1}],
          "steps": 10,
          "limits": {"max_workers": 4, "max_steps": 100,
                     "max_compute_units": 10000, "max_cost_units": 1000,
                     "max_restarts": 2}}),
        ("/research-lab/gated/rd/distributed/checkpoint-id",
         {"config": _CONFIG, "step": 10}),
        ("/research-lab/gated/rd/distributed/verify-checkpoint-chain",
         {"config": _CONFIG,
          "checkpoints": [{"step": 10, "parent_id": None, "id": _CKPT1},
                          {"step": 20, "parent_id": _CKPT1,
                           "id": _CKPT2}]}),
        ("/research-lab/gated/rd/distributed/transition",
         {"state": "pending", "event": "start", "restarts_used": 0,
          "max_restarts": 2}),
        ("/research-lab/gated/rd/hardware/benchmark",
         {"series": [1.0, 2.0, 3.0],
          "candidates": [{"name": "c1", "device": "cpu",
                          "runs": [[1.0, 1.5, 2.25], [1.0, 1.5, 2.25]]}],
          "alpha": 0.5, "tolerance": 1e-9}),
        ("/research-lab/gated/rd/marketplace/validate-listing",
         {"listing": _LISTING}),
        ("/research-lab/gated/rd/marketplace/review-transition",
         {"state": "draft", "action": "submit", "author_id": "author-1"}),
        ("/research-lab/gated/rd/marketplace/check-entitlement",
         {"listing_id": _LISTING_ID,
          "listing_state": "approved_for_listing",
          "grants": [{"user_id": "u1", "listing_id": _LISTING_ID,
                      "scope": "paper_use",
                      "expires_at": "2027-01-01T00:00:00Z"}],
          "user_id": "u1", "action": "paper_use",
          "now": "2026-12-22T00:00:00Z"}),
        ("/research-lab/gated/rd/research-agent/evaluate-session",
         {"agent_id": "agent-1",
          "steps": [{"tool": "backtest", "compute_units": 40,
                     "wall_seconds": 10}],
          "budget": {"max_steps": 5, "max_compute_units": 100,
                     "max_wall_seconds": 60,
                     "allowed_tools": ["backtest"]},
          "backtest": _BACKTEST,
          "approval": {"approver": "human-1", "decision": "approved",
                       "approved_fingerprint":
                           _BACKTEST["expected_fingerprint"]}}),
    ]


@pytest.fixture()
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


def test_analyst_allowed_every_new_gated_route_paper_only(client):
    cases = _cases()
    assert len(cases) == 45
    for path, payload in cases:
        resp = client.post(path, json=payload, headers=ANALYST)
        assert resp.status_code == 200, (path, resp.text)
        body = resp.json()
        assert body["live_trading_authorized"] is False, path
        assert body.get("live_execution") is False, path


def test_viewer_and_unknown_denied_every_new_gated_route(client):
    for path, payload in _cases():
        assert client.post(path, json=payload,
                           headers=VIEWER).status_code == 403, path
        assert client.post(path, json=payload).status_code == 401, path


def test_unconfigured_auth_is_503(client, monkeypatch):
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS")
    path, payload = _cases()[0]
    assert client.post(path, json=payload,
                       headers=ANALYST).status_code == 503


def test_unknown_field_and_bool_as_number_rejected(client):
    path, payload = _cases()[2]  # sor/select-venue
    bad = {**payload, "live": True}
    assert client.post(path, json=bad,
                       headers=ANALYST).status_code == 422
    bad = {**payload, "qty": True}
    assert client.post(path, json=bad,
                       headers=ANALYST).status_code == 422
    # Missing explicit threshold must not silently default.
    path, payload = _cases()[12]  # arbitrage/research
    bad = {k: v for k, v in payload.items() if k != "fee_bps"}
    assert client.post(path, json=bad,
                       headers=ANALYST).status_code == 422


def test_no_billing_or_live_routing_surface(client):
    # SOR selects but never routes; a live venue is excluded.
    path, payload = _cases()[2]
    live = {**payload, "venues": [{**payload["venues"][0],
                                   "mode": "live"}]}
    body = client.post(path, json=live, headers=ANALYST).json()
    assert body["ok"] is False and body["routed"] is False
    body = client.post(path, json=payload, headers=ANALYST).json()
    assert body["routed"] is False
    # Billing/live capability requests are denied wholesale.
    path, payload = _cases()[30]  # sandbox negotiation
    for capability in ("billing", "live_orders", "withdrawals"):
        bad = {**payload, "requested": [capability]}
        body = client.post(path, json=bad, headers=ANALYST).json()
        assert body["ok"] is False and body["routed"] is False
        assert body["verdict"] == "denied_capability_requested"
    # Marketplace listing carrying a price is refused; live_use denied.
    path, payload = _cases()[41]
    bad = {"listing": {**payload["listing"], "price_usd": 10}}
    body = client.post(path, json=bad, headers=ANALYST).json()
    assert body["pass"] is False
    assert body["reason"] == "payments_out_of_scope"
    assert body["payments_enabled"] is False
    path, payload = _cases()[44 - 1]  # check-entitlement
    bad = {**payload, "action": "live_use"}
    body = client.post(path, json=bad, headers=ANALYST).json()
    assert body["entitled"] is False


def test_caller_asserted_claims_labelled_unverified(client):
    checks = [(5, "rights_verified"), (13, "entitlement_verified"),
              (22, "independent_approval_verified"),
              (43, "grant_source_verified"),
              (44, "approver_identity_verified")]
    cases = _cases()
    for index, field in checks:
        path, payload = cases[index]
        body = client.post(path, json=payload, headers=ANALYST).json()
        assert body[field] is False, path


def test_manifest_base64_strict_and_tamper_fails(client):
    path, payload = _cases()[21]
    bad = {"files_base64": {"a.txt": "!!!not-base64!!!"},
           "manifest": payload["manifest"]}
    assert client.post(path, json=bad,
                       headers=ANALYST).status_code == 422
    tampered = {"files_base64":
                {"a.txt": base64.b64encode(b"bye").decode()},
                "manifest": payload["manifest"]}
    body = client.post(path, json=tampered, headers=ANALYST).json()
    assert body["pass"] is False


def test_cpu_bounds_at_edge(client):
    path, payload = _cases()[23]  # purged-kfold
    bad = {**payload, "n_samples": 10 ** 9}
    assert client.post(path, json=bad,
                       headers=ANALYST).status_code == 422
    path, payload = _cases()[35]  # trace-fuzz
    bad = {**payload, "trials": 10000}
    assert client.post(path, json=bad,
                       headers=ANALYST).status_code == 422
