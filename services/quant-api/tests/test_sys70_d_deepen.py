"""Sys70 Team D deepen: systems 25/31/46/49 masking & bounds fixes.

Paper-only diagnostics; nothing here routes orders or authorises live
trading, and every system remains partial.
"""
import asyncio
import math
import struct

import pytest

from osiris_api.event_graph_temporal import evaluate_temporal_event_graph
from osiris_api.feed_latency_diagnostics import evaluate_feed_latency
from osiris_api.knowledge_graph import GraphRejected, KnowledgeGraph
from osiris_api.options_chain_intelligence import evaluate_options_chain
from osiris_api.research_lab.derivatives import implied_vol, price_and_greeks
from osiris_api.shadow_divergence import evaluate_shadow_divergence
from osiris_api.ultra_fast_engine import UltraFastEngine

# --- 25 Options & Derivatives ------------------------------------------

def test_vol_zero_greeks_carry_theta_and_rho():
    call = price_and_greeks(120, 100, 1, 0.05, 0.0, 0.02, "call")
    assert call["theta"] == pytest.approx(
        0.02 * 120 * math.exp(-0.02) - 0.05 * 100 * math.exp(-0.05))
    assert call["rho"] == pytest.approx(100 * math.exp(-0.05))
    put = price_and_greeks(80, 100, 1, 0.05, 0.0, 0.02, "put")
    assert put["theta"] == pytest.approx(
        -0.02 * 80 * math.exp(-0.02) + 0.05 * 100 * math.exp(-0.05))
    assert put["rho"] == pytest.approx(-100 * math.exp(-0.05))
    otm = price_and_greeks(80, 100, 1, 0.05, 0.0, 0.02, "call")
    assert otm["theta"] == otm["rho"] == otm["price"] == 0.0
    # Continuity: tiny vol approaches the deterministic Greeks.
    near = price_and_greeks(120, 100, 1, 0.05, 1e-6, 0.02, "call")
    assert near["theta"] == pytest.approx(call["theta"], abs=1e-3)
    assert near["rho"] == pytest.approx(call["rho"], abs=1e-3)


def test_implied_vol_ceiling_saturation_refused_not_masked():
    # Inside no-arbitrage bounds (upper=100) but needs vol >> 5.
    out = implied_vol(99.999999, 100, 100, 0.01, 0.0, 0.0, "call")
    assert out["pass"] is False
    assert out["reason"] == "implied_vol_above_search_ceiling"
    assert out["price_at_vol_ceiling"] < 99.999999
    # A genuinely high-but-solvable vol still round-trips.
    price = price_and_greeks(100, 100, 0.5, 0.0, 3.0, 0.0, "call")["price"]
    solved = implied_vol(price, 100, 100, 0.5, 0.0, 0.0, "call")
    assert solved["pass"] and solved["implied_vol"] == pytest.approx(3.0, abs=1e-6)


def _contract(strike, kind, iv, days=30):
    return {"strike": strike, "kind": kind, "expiry_days": days,
            "implied_vol": iv, "open_interest": 10, "volume": 1}


def test_chain_arbitrage_violations_flagged():
    # ATM IV spike makes the 100 call worth more than the 90 call.
    contracts = [_contract(k, "call", iv)
                 for k, iv in [(90, 0.1), (100, 0.9), (110, 0.1)]]
    contracts += [_contract(k, "put", 0.2) for k in (90, 100, 110)]
    out = evaluate_options_chain(contracts, spot=100)
    assert out["arbitrage_free"] is False
    assert out["arbitrage_violation_count"] >= 1
    assert out["verdict"] == "arbitrage_violations_found"
    kinds = {v["kind"] for v in out["arbitrage_violations"]}
    assert "vertical_spread_bound" in kinds
    assert "put_call_parity" in kinds  # call/put IV mismatch at 100
    assert out["live_trading_authorized"] is False


def test_chain_calendar_total_variance_and_clean_chain():
    contracts = []
    for strike in (90, 100, 110):
        for kind in ("call", "put"):
            contracts.append(_contract(strike, kind, 0.6, days=30))
            contracts.append(_contract(strike, kind, 0.1, days=365))
    out = evaluate_options_chain(contracts, spot=100)
    assert "calendar_total_variance" in {
        v["kind"] for v in out["arbitrage_violations"]}

    clean = [_contract(k, kind, 0.2) for k in (90, 100, 110)
             for kind in ("call", "put")]
    out = evaluate_options_chain(clean, spot=100, iv_history=[0.1, 0.15])
    assert out["arbitrage_free"] is True
    assert out["verdict"] == "diagnostics_computed"
    # Current IV 0.2 above history max: rank clamps, flag tells truth.
    assert out["iv_rank"] == 1.0
    assert out["iv_rank_unclamped"] == pytest.approx(2.0)
    assert out["current_iv_outside_history"] is True


# --- 31 Shadow Trading ---------------------------------------------------

def _shadow(i, shadow_price):
    return {"id": str(i), "symbol": "X", "side": "buy", "qty": 1,
            "shadow_price": shadow_price, "reference_price": 100,
            "shadow_fee": 0, "reference_fee": 0, "latency_ms": 1}


def test_shadow_offsetting_divergence_not_masked_by_mean():
    records = [_shadow(i, 110 if i % 2 == 0 else 90) for i in range(10)]
    out = evaluate_shadow_divergence(records)
    assert out["mean_total_cost_bps"] == pytest.approx(0.0)
    assert out["mean_abs_total_cost_bps"] == pytest.approx(1000.0)
    assert out["within_tolerance_share"] == 0.0
    assert out["verdict"] == "offsetting_divergence_masked_by_mean"
    assert out["best_record"]["total_cost_bps"] == pytest.approx(-1000.0)
    assert out["worst_record"]["total_cost_bps"] == pytest.approx(1000.0)
    assert out["shadow_better_share"] == out["shadow_worse_share"] == 0.5
    assert out["routed"] is False
    assert out["live_trading_authorized"] is False
    flat = evaluate_shadow_divergence([_shadow(i, 100) for i in range(10)])
    assert flat["verdict"] == "within_tolerance"


def test_shadow_aggregate_overflow_fails_closed():
    big = {"id": "a", "symbol": "X", "side": "buy", "qty": 1e308,
           "shadow_price": 1.0, "reference_price": 1.0,
           "shadow_fee": 0, "reference_fee": 0, "latency_ms": 0}
    # Each pnl divergence is finite (~1e308) but the total overflows.
    records = [dict(big, id=str(i), shadow_price=0.5) for i in range(10)]
    with pytest.raises(ValueError):
        evaluate_shadow_divergence(records)


# --- 46 Ultra-fast Feed Engine -------------------------------------------

_NS = 1_700_000_000_000_000_000


def _samples(sequences, latency_ms=1):
    return [{"symbol": "ABC", "sequence": seq,
             "event_time_ns": _NS + i * 10_000_000,
             "receive_time_ns": _NS + i * 10_000_000 + latency_ms * 1_000_000}
            for i, seq in enumerate(sequences)]


def test_feed_out_of_order_breaks_slo():
    out = evaluate_feed_latency(_samples([1, 3, 2] + list(range(4, 21))))
    assert out["out_of_order_arrivals"] == 1
    assert out["missing_sequences"] == out["duplicate_sequences"] == 0
    assert out["verdict"] == "integrity_violations"
    assert out["slo_met"] is False


def test_feed_stale_budget_not_masked_by_loose_slo():
    out = evaluate_feed_latency(_samples(range(20), latency_ms=500),
                                slo_p99_ms=1000, max_stale_ms=100)
    assert out["latency"]["stale_share"] == 1.0
    assert out["verdict"] == "slo_breached"
    assert out["slo_met"] is False


def test_feed_unbounded_ints_fail_closed_not_crash():
    huge = [{"symbol": "X", "sequence": 10 ** 400,
             "event_time_ns": 1, "receive_time_ns": 10 ** 400}]
    with pytest.raises(ValueError):
        evaluate_feed_latency(huge)
    bad_symbol = _samples(range(20))
    bad_symbol[0]["symbol"] = "AB\nC"
    with pytest.raises(ValueError):
        evaluate_feed_latency(bad_symbol)


def test_engine_sequence_gap_and_uint32_wrap_accounted():
    async def run():
        engine = UltraFastEngine(capacity=16, max_stale_ms=60_000)
        await engine.start()
        import time
        now = time.time_ns()
        pack = struct.Struct("<QddI").pack
        assert await engine.ingest_raw_packet(pack(now, 100.0, 1.0, 10), "X")
        assert await engine.ingest_raw_packet(pack(now, 100.0, 1.0, 13), "X")
        stats = engine.get_stats()
        assert stats["sequence_gap_events"] == 1
        assert stats["missing_sequences"] == 2
        assert await engine.ingest_raw_packet(
            pack(now, 100.0, 1.0, 0xFFFFFFFF), "Y")
        assert await engine.ingest_raw_packet(pack(now, 100.0, 1.0, 0), "Y")
        assert engine.get_stats()["sequence_wraps"] == 1
        # Duplicate after wrap still rejected.
        assert not await engine.ingest_raw_packet(pack(now, 100.0, 1.0, 0), "Y")
        await engine.stop()
    asyncio.run(run())


# --- 49 Knowledge Graph & Event Correlation ------------------------------

def _event(event_id, occurred="2026-01-01T00:00:00Z"):
    return {"id": event_id, "kind": "k", "occurred_at": occurred,
            "source": "wire"}


def _edge(src, dst, rel="supports", weight=0.8, provenance="p1",
          observed="2026-01-02T00:00:00Z"):
    return {"src": src, "dst": dst, "rel": rel, "weight": weight,
            "provenance": provenance, "observed_at": observed}


def test_temporal_causal_cycle_and_backdated_observation():
    events = [_event("A"), _event("B"), _event("C")]
    edges = [_edge("A", "B", rel="causes",
                   observed="2025-01-01T00:00:00Z"),  # before A occurred
             _edge("B", "A", rel="causes"),
             _edge("A", "C")]
    out = evaluate_temporal_event_graph(
        events, edges, now="2026-01-03T00:00:00Z")
    assert out["causal_cycles"] == [["A", "B"]]
    reasons = {v["reason"] for v in out["temporal_violations"]}
    assert "edge_observed_before_event" in reasons
    assert out["verdict"] == "temporal_violations_found"
    assert out["causal_claim"] is False
    assert out["live_trading_authorized"] is False


def test_temporal_reverse_contradiction_and_duplicate_degree():
    events = [_event("A"), _event("B"), _event("C")]
    edges = [_edge("A", "B"), _edge("B", "A", rel="contradicts",
                                    provenance="p2"),
             # Same triple asserted twice: corroboration, not degree.
             _edge("A", "C", weight=0.8, provenance="p1"),
             _edge("A", "C", weight=0.8, provenance="p2")]
    out = evaluate_temporal_event_graph(
        events, edges, now="2026-01-03T00:00:00Z")
    kinds = {c["kind"] for c in out["conflicts"]}
    assert "support_and_contradiction_reverse_direction" in kinds
    assert out["duplicate_assertions"] == 1
    assert out["corroboration"]["C"] == 2
    single = evaluate_temporal_event_graph(
        events, edges[:3], now="2026-01-03T00:00:00Z")
    assert out["decayed_weighted_degree"]["C"] == pytest.approx(
        single["decayed_weighted_degree"]["C"])


def test_knowledge_graph_huge_int_weight_rejected_not_crash():
    graph = KnowledgeGraph()
    graph.add_node("a", "k")
    graph.add_node("b", "k")
    with pytest.raises(GraphRejected):
        graph.add_edge("a", "b", "supports", weight=10 ** 400,
                       provenance="p")
    with pytest.raises(GraphRejected):
        graph.correlation_candidates(min_jaccard=10 ** 400)
