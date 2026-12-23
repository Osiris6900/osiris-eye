"""Slice-E partial deepening: systems 25 / 31 / 46 / 49 (paper-only).

Each engine is a pure caller-snapshot diagnostic plus an RBAC-gated
route; none promotes its system in the 70-system registry and none
authorises live trading, a feed, or a causal claim.
"""
import json
import math

import pytest
from fastapi.testclient import TestClient

from osiris_api.event_graph_temporal import evaluate_temporal_event_graph
from osiris_api.feed_latency_diagnostics import evaluate_feed_latency
from osiris_api.main import app
from osiris_api.options_chain_intelligence import evaluate_options_chain
from osiris_api.shadow_divergence import evaluate_shadow_divergence

BASE = "/api/v1/intelligence/systems-e"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-e"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-e"}


# --- System 25: options chain intelligence ----------------------------

def _chain():
    contracts = []
    for strike, oi in [(90, 100), (100, 1000), (110, 100)]:
        for kind in ("call", "put"):
            contracts.append({
                "strike": strike, "kind": kind, "expiry_days": 30,
                "implied_vol": 0.2, "open_interest": oi, "volume": 10})
    return contracts


def test_options_chain_known_values():
    out = evaluate_options_chain(_chain(), spot=100,
                                 iv_history=[0.1, 0.2, 0.3])
    assert out["system"] == 25
    assert out["nearest_max_pain_strike"] == 100.0
    assert out["per_expiry"][0]["holder_payout_at_max_pain"] == 200_000.0
    assert out["put_call_volume_ratio"] == 1.0
    assert out["put_call_open_interest_ratio"] == 1.0
    assert out["top_strike_oi_share"] == pytest.approx(2000 / 2400)
    assert out["oi_herfindahl"] == pytest.approx(0.7083333, abs=1e-6)
    # Symmetric chain: call and put GEX cancel under the assumed sign
    # convention, which is labelled an assumption, not an observation.
    assert out["net_gex_per_1pct"] == pytest.approx(0.0, abs=1e-6)
    assert out["call_gex_per_1pct"] > 0 > out["put_gex_per_1pct"]
    assert out["dealer_positioning_observed"] is False
    assert out["iv_rank"] == pytest.approx(0.5)
    assert out["iv_percentile"] == pytest.approx(2 / 3)
    assert out["verdict"] == "diagnostics_computed"
    assert out["validated_edge"] is False
    assert out["live_trading_authorized"] is False


def test_options_chain_skew_and_term_structure():
    contracts = []
    for strike in (80, 90, 100, 110, 120):
        iv = 0.25 - 0.5 * math.log(strike / 100)  # exact linear skew
        for kind in ("call", "put"):
            contracts.append({
                "strike": strike, "kind": kind, "expiry_days": 30,
                "implied_vol": iv, "open_interest": 10, "volume": 1})
        contracts.append({
            "strike": strike, "kind": "call", "expiry_days": 90,
            "implied_vol": iv + 0.05, "open_interest": 10, "volume": 1})
    out = evaluate_options_chain(contracts, spot=100)
    assert out["per_expiry"][0]["iv_skew_slope"] == pytest.approx(-0.5)
    # ATM IV rises 0.05 over 60 days = 0.05 * 365/60 per year.
    assert out["iv_term_structure_slope_per_year"] == pytest.approx(
        0.05 * 365 / 60)
    assert out["iv_term_structure_inverted"] is False


def test_options_chain_insufficient_and_zero_call_ratio():
    out = evaluate_options_chain(_chain()[:2], spot=100)
    assert out["verdict"] == "insufficient_chain"
    assert out["iv_term_structure_slope_per_year"] is None
    puts_only = [c for c in _chain() if c["kind"] == "put"]
    out = evaluate_options_chain(puts_only, spot=100)
    assert out["put_call_volume_ratio"] is None  # never fabricated
    assert out["net_gex_per_1pct"] < 0


@pytest.mark.parametrize("contracts,kw", [
    ([], {"spot": 100}),
    (_chain() + [_chain()[0]], {"spot": 100}),  # duplicate contract
    ([{**_chain()[0], "implied_vol": 0}], {"spot": 100}),
    ([{**_chain()[0], "expiry_days": 0}], {"spot": 100}),
    ([{**_chain()[0], "open_interest": True}], {"spot": 100}),
    ([{**_chain()[0], "extra": 1}], {"spot": 100}),
    (_chain(), {"spot": float("nan")}),
    (_chain(), {"spot": 100, "iv_history": [0.2]}),
])
def test_options_chain_rejects_malformed(contracts, kw):
    with pytest.raises(ValueError):
        evaluate_options_chain(contracts, **kw)


# --- System 31: shadow divergence --------------------------------------

def _record(i, side, shadow, *, ref=100.0, shadow_fee=1.0,
            reference_fee=1.0):
    return {"id": str(i), "symbol": "ABC", "side": side, "qty": 10,
            "shadow_price": shadow, "reference_price": ref,
            "shadow_fee": shadow_fee, "reference_fee": reference_fee,
            "latency_ms": 2}


def test_shadow_divergence_known_values():
    out = evaluate_shadow_divergence(
        [_record(1, "buy", 101), _record(2, "sell", 99)])
    # Both fills are 1% worse than reference, side-aware: +100 bps.
    assert out["mean_total_cost_bps"] == pytest.approx(100.0)
    assert out["mean_slippage_bps"] == pytest.approx(100.0)
    assert out["mean_fee_diff_bps"] == 0.0
    assert out["total_pnl_divergence"] == pytest.approx(-20.0)
    assert out["within_tolerance_share"] == 0.0
    assert out["verdict"] == "insufficient_data"
    assert out["routed"] is False
    assert out["reference_fills_verified_live"] is False


def test_shadow_divergence_fee_bps_and_bias_verdicts():
    # Fee 2 vs 1 on 1000 notional = +10 bps, no slippage.
    out = evaluate_shadow_divergence(
        [_record(i, "buy", 100, shadow_fee=2.0) for i in range(10)])
    assert out["mean_total_cost_bps"] == pytest.approx(10.0)
    assert out["verdict"] == "shadow_systematically_worse"
    better = evaluate_shadow_divergence(
        [_record(i, "buy", 99) for i in range(10)])
    assert better["mean_total_cost_bps"] == pytest.approx(-100.0)
    assert better["verdict"] == "shadow_systematically_better_unverified"
    flat = evaluate_shadow_divergence(
        [_record(i, "buy", 100) for i in range(10)])
    assert flat["verdict"] == "within_tolerance"
    assert flat["within_tolerance_share"] == 1.0


@pytest.mark.parametrize("records,kw", [
    ([], {}),
    ([_record(1, "buy", 101), _record(1, "buy", 101)], {}),  # dup id
    ([_record(1, "hold", 101)], {}),
    ([{**_record(1, "buy", 101), "qty": 0}], {}),
    ([{**_record(1, "buy", 101), "shadow_fee": -1}], {}),
    ([_record(1, "buy", 101)], {"tolerance_bps": -1}),
])
def test_shadow_divergence_rejects_malformed(records, kw):
    with pytest.raises(ValueError):
        evaluate_shadow_divergence(records, **kw)


# --- System 46: feed latency diagnostics --------------------------------

_NS = 1_700_000_000_000_000_000


def _samples(sequences, latencies_ms=None):
    samples = []
    for i, seq in enumerate(sequences):
        latency = 1 if latencies_ms is None else latencies_ms[i]
        event = _NS + i * 10_000_000
        samples.append({
            "symbol": "ABC", "sequence": seq, "event_time_ns": event,
            "receive_time_ns": event + latency * 1_000_000})
    return samples


def test_feed_latency_percentiles_known_values():
    out = evaluate_feed_latency(
        _samples(range(100), [i + 1 for i in range(100)]),
        slo_p99_ms=100)
    assert out["latency"]["mean_ms"] == pytest.approx(50.5)
    assert out["latency"]["p50_ms"] == 50.0
    assert out["latency"]["p95_ms"] == 95.0
    assert out["latency"]["p99_ms"] == 99.0
    assert out["latency"]["max_ms"] == 100.0
    assert out["mean_interarrival_ms"] == pytest.approx(11.0)
    assert out["interarrival_jitter_ms"] == pytest.approx(0.0)
    assert out["verdict"] == "slo_met_on_caller_samples"
    assert out["slo_met"] is True
    assert out["production_latency_proven"] is False
    assert out["clock_sync_verified"] is False


def test_feed_latency_breach_gap_duplicate_and_skew_fail_closed():
    breached = evaluate_feed_latency(
        _samples(range(100), [i + 1 for i in range(100)]), slo_p99_ms=50)
    assert breached["verdict"] == "slo_breached"
    assert breached["slo_met"] is False

    messy = evaluate_feed_latency(
        _samples([1, 2, 4, 4, 3] + list(range(5, 20))))
    assert messy["missing_sequences"] == 0  # 3 arrived late, not lost
    assert messy["duplicate_sequences"] == 1
    assert messy["out_of_order_arrivals"] == 1
    assert messy["verdict"] == "integrity_violations"
    assert messy["slo_met"] is False

    gapped = evaluate_feed_latency(_samples(list(range(10))
                                            + list(range(11, 21))))
    assert gapped["missing_sequences"] == 1
    assert gapped["slo_met"] is False

    skewed = _samples(range(20))
    skewed[0]["receive_time_ns"] = skewed[0]["event_time_ns"] - 1
    out = evaluate_feed_latency(skewed)
    assert out["clock_skew_samples"] == 1
    assert out["latency"]["count"] == 19  # skew sample excluded, counted
    assert out["slo_met"] is False

    few = evaluate_feed_latency(_samples(range(5)))
    assert few["verdict"] == "insufficient_data"
    assert few["slo_met"] is False


@pytest.mark.parametrize("samples,kw", [
    ([], {}),
    ([{**_samples([1])[0], "sequence": True}], {}),
    ([{**_samples([1])[0], "sequence": -1}], {}),
    ([{**_samples([1])[0], "extra": 1}], {}),
    (_samples(range(20)), {"slo_p99_ms": 0}),
])
def test_feed_latency_rejects_malformed(samples, kw):
    with pytest.raises(ValueError):
        evaluate_feed_latency(samples, **kw)


# --- System 49: temporal event graph ------------------------------------

NOW = "2026-12-23T00:00:00+00:00"


def _event(event_id, occurred="2026-12-20T00:00:00+00:00"):
    return {"id": event_id, "kind": "event", "occurred_at": occurred,
            "source": "wire"}


def _edge(src, dst, rel="supports", weight=0.8, provenance="p1",
          observed="2026-12-20T00:00:00+00:00"):
    return {"src": src, "dst": dst, "rel": rel, "weight": weight,
            "provenance": provenance, "observed_at": observed}


def test_temporal_graph_decay_known_values():
    out = evaluate_temporal_event_graph(
        [_event("a"), _event("b"), _event("c")],
        [_edge("a", "b", weight=0.8),  # 72h old = one half-life
         _edge("b", "c", weight=0.6, provenance="p2", observed=NOW)],
        now=NOW, half_life_hours=72)
    strongest = out["strongest_effective_edges"]
    assert strongest[0]["effective_weight"] == pytest.approx(0.6)
    assert strongest[1]["effective_weight"] == pytest.approx(0.4)
    assert out["corroboration"] == {"a": 0, "b": 1, "c": 1}
    assert out["decayed_weighted_degree"]["b"] == pytest.approx(1.0)
    assert out["connected_components_at_threshold"] == 1
    assert out["verdict"] == "evaluated_no_conflicts"
    assert out["causal_claim"] is False
    assert out["decay_calibrated"] is False


def test_temporal_graph_conflicts_and_violations():
    conflicted = evaluate_temporal_event_graph(
        [_event("a"), _event("b"), _event("c")],
        [_edge("a", "b"), _edge("a", "b", rel="contradicts",
                                provenance="p2"),
         _edge("b", "c", weight=0.9),
         _edge("b", "c", weight=0.4, provenance="p2")],
        now=NOW)
    kinds = {c["kind"] for c in conflicted["conflicts"]}
    assert kinds == {"support_and_contradiction", "weight_disagreement"}
    assert conflicted["verdict"] == "conflicts_require_review"

    backwards = evaluate_temporal_event_graph(
        [_event("late", occurred="2026-12-22T00:00:00+00:00"),
         _event("early"), _event("c")],
        [_edge("late", "early", rel="causes", observed=NOW)],
        now=NOW)
    assert backwards["temporal_violations"][0]["reason"] == \
        "cause_occurred_after_effect"
    assert backwards["verdict"] == "temporal_violations_found"


@pytest.mark.parametrize("events,edges,kw", [
    ([], [], {}),
    ([_event("a"), _event("a")], [], {}),
    ([_event("a")], [_edge("a", "ghost")], {}),
    ([_event("a")], [_edge("a", "a")], {}),
    ([_event("a"), _event("b")], [_edge("a", "b", rel="proves")], {}),
    ([_event("a"), _event("b")], [_edge("a", "b", weight=1.5)], {}),
    ([_event("a", occurred="2026-12-24T00:00:00+00:00")], [], {}),
    ([_event("a")], [], {"half_life_hours": 0}),
])
def test_temporal_graph_rejects_malformed(events, edges, kw):
    with pytest.raises(ValueError):
        evaluate_temporal_event_graph(events, edges, now=NOW, **kw)


# --- RBAC-gated routes ---------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-e",
        "analyst": "fixture-analyst-token-e"}))
    return TestClient(app)


ENDPOINTS = ["/options-chain/evaluate", "/shadow-divergence/evaluate",
             "/feed-latency/evaluate", "/temporal-event-graph/evaluate"]


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_viewer_403_before_validation_and_anonymous_401(client, endpoint):
    garbage = {"unexpected": True}  # would 422 for an analyst
    assert client.post(BASE + endpoint, json=garbage,
                       headers=VIEWER).status_code == 403
    assert client.post(BASE + endpoint, json=garbage).status_code == 401
    assert client.post(BASE + endpoint, json=garbage,
                       headers=ANALYST).status_code == 422


def test_analyst_evaluations_succeed_paper_only(client):
    response = client.post(BASE + "/options-chain/evaluate",
                           headers=ANALYST,
                           json={"contracts": _chain(), "spot": 100})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["system"] == 25 and body["role"] == "analyst"
    assert body["live_trading_authorized"] is False

    response = client.post(
        BASE + "/shadow-divergence/evaluate", headers=ANALYST,
        json={"records": [_record(1, "buy", 101)]})
    assert response.status_code == 200, response.text
    assert response.json()["system"] == 31

    response = client.post(BASE + "/feed-latency/evaluate",
                           headers=ANALYST,
                           json={"samples": _samples(range(20))})
    assert response.status_code == 200, response.text
    assert response.json()["system"] == 46

    response = client.post(
        BASE + "/temporal-event-graph/evaluate", headers=ANALYST,
        json={"events": [_event("a"), _event("b"), _event("c")],
              "edges": [_edge("a", "b")], "now": NOW})
    assert response.status_code == 200, response.text
    assert response.json()["system"] == 49
