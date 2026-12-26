"""Sys70 Team F deepening: System 61 (deployment/rollback) + 63 (venue).

Pins real audit gaps: stale shadow passes, whitespace self-compare,
health-window flapping, huge-int crashes, unbounded gate config,
zero-reliability paths, stale cheap venue cost, unknown-RTT scoring,
and provider failover flapping. Paper-only throughout.
"""
import hashlib
import json
import math

import pytest

from osiris_api.deployment_rollout_engine import (
    RolloutRejected,
    evaluate_deployment_rollout,
    wilson_upper_bound,
)
from osiris_api.market_connectivity import (
    RateLimited,
    endpoint_health_score,
    jittered_reconnect_delay,
)
from osiris_api.market_gateway import MarketDataGateway, MarketDataUnavailable
from osiris_api.model_release_gate import evaluate_model
from osiris_api.model_rollback import (
    ModelDeploymentController,
    RollbackRejected,
    evaluate_model_rollback,
)
from osiris_api.provider_router import MultiProviderMarketDataRouter
from osiris_api.venue_intelligence import VenueRejected, compare_venues
from osiris_api.venue_path_engine import (
    VenuePathRejected,
    allocate_paper_order,
    best_network_path,
    evaluate_venue_path_intelligence,
    venue_history_stats,
)

HUGE = 10**400


def _controller():
    c = ModelDeploymentController(breach_windows=2)
    c.register("v1", baseline_error_rate=0.01)
    c.register("v2", baseline_error_rate=0.01)
    c.activate_paper("v1")
    return c


def _shadow(c, cand_err=0.01, incumbent="v1"):
    return c.shadow_compare(
        "v2", incumbent, samples=500, candidate_error_rate=cand_err,
        incumbent_error_rate=0.01, candidate_latency_p95_ms=100,
        incumbent_latency_p95_ms=100)


# --- System 61: model rollback -------------------------------------------

def test_shadow_whitespace_self_compare_rejected():
    c = _controller()
    with pytest.raises(RollbackRejected, match="candidate_equals_incumbent"):
        _shadow(c, incumbent=" v2 ")
    assert c.activate_paper.__self__._versions["v2"]["state"] == "registered"


def test_failed_reshadow_revokes_stale_pass():
    c = _controller()
    assert _shadow(c)["shadow"]["passed"] is True
    assert _shadow(c, cand_err=0.50)["shadow"]["passed"] is False
    with pytest.raises(RollbackRejected, match="shadow_compare_required"):
        c.activate_paper("v2")
    # Fresh pass re-earns activation.
    assert _shadow(c)["shadow"]["passed"] is True
    assert c.activate_paper("v2")["live_trading_authorized"] is False


def test_rolled_back_version_needs_fresh_shadow_to_return():
    c = _controller()
    _shadow(c)
    c.activate_paper("v2")
    c.rollback(reason="bad")
    with pytest.raises(RollbackRejected, match="shadow_compare_required"):
        c.activate_paper("v2")
    _shadow(c)
    assert c.activate_paper("v2")["active_version"] == "v2"


def test_tiny_healthy_window_does_not_reset_breach_streak():
    c = _controller()
    _shadow(c)
    c.activate_paper("v2")
    first = c.observe_health("v2", error_rate=0.20, latency_p95_ms=100,
                             samples=500)
    assert first["consecutive_breaches"] == 1
    tiny = c.observe_health("v2", error_rate=0.0, latency_p95_ms=10,
                            samples=1)
    assert tiny["inconclusive"] is True
    assert tiny["consecutive_breaches"] == 1  # flap attempt ignored
    second = c.observe_health("v2", error_rate=0.20, latency_p95_ms=100,
                              samples=500)
    assert second["auto_rolled_back"] is True
    assert second["rolled_back_to"] == "v1"


def test_tiny_breach_window_does_not_trigger_rollback():
    c = _controller()
    _shadow(c)
    c.activate_paper("v2")
    out = c.observe_health("v2", error_rate=1.0, latency_p95_ms=100,
                           samples=2)
    assert out["inconclusive"] is True
    assert out["auto_rolled_back"] is False
    assert out["consecutive_breaches"] == 0


def test_huge_int_metrics_fail_closed_not_crash():
    c = _controller()
    with pytest.raises(RollbackRejected):
        c.register("v9", baseline_error_rate=HUGE)
    with pytest.raises(RollbackRejected):
        c.observe_health("v1", error_rate=0.01, latency_p95_ms=HUGE)
    with pytest.raises(RollbackRejected):
        ModelDeploymentController(max_latency_p95_ms=HUGE)


def test_audit_log_is_deep_copy():
    c = _controller()
    log = c.audit_log()
    log[0]["detail"]["baseline_error_rate"] = 0.99
    assert c.verify_audit_chain() is True


def test_scenario_unknown_config_key_rejected_not_typeerror():
    with pytest.raises(RollbackRejected, match="invalid_config"):
        evaluate_model_rollback({
            "config": {"live_trading_authorized": True},
            "versions": [{"version": "a", "baseline_error_rate": 0.01}],
            "steps": []})


# --- System 61: release gate + rollout engine ----------------------------

_GOOD = {"train_end": 100, "test_start": 101, "observations": 150,
         "leakage_checks_passed": True, "estimated_cost_bps": 2,
         "gross_edge_bps": 3, "model_approved": True}


def test_release_gate_huge_and_unbounded_bps_fail_closed():
    # Magnitude overflow raises ValueError (route maps it to 422),
    # never an uncaught OverflowError crash.
    for override in ({"gross_edge_bps": HUGE},
                     {"estimated_cost_bps": HUGE},
                     {"gross_edge_bps": 1e12}):
        with pytest.raises(ValueError, match="invalid_cost_or_edge"):
            evaluate_model(**{**_GOOD, **override})
    for override in ({"train_end": -5}, {"observations": HUGE}):
        out = evaluate_model(**{**_GOOD, **override})
        assert out["paper_research_eligible"] is False
        assert out["live_execution_enabled"] is False
    assert evaluate_model(**_GOOD)["paper_research_eligible"] is True


_MANIFEST = {"model": "alpha", "version": "v2"}
_DIGEST = hashlib.sha256(json.dumps(
    _MANIFEST, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _rollout(**overrides):
    payload = {
        "candidate_version": "v2", "incumbent_version": "v1",
        "artifact": {"digest_sha256": _DIGEST, "manifest": dict(_MANIFEST)},
        "compatibility": {"candidate_schema_version": 3,
                          "incumbent_schema_version": 2,
                          "migration_reversible": True,
                          "feature_flag_kill_switch": True},
        "stages": [{"name": "canary", "paper_traffic_percent": 5,
                    "min_samples": 1000, "max_error_rate": 0.01,
                    "max_latency_p95_ms": 200, "min_soak_seconds": 600}],
        "observations": [],
    }
    payload.update(overrides)
    return payload


def test_rollout_gate_cannot_be_configured_away():
    payload = _rollout()
    payload["stages"][0]["max_error_rate"] = 1.0  # pass-anything ceiling
    with pytest.raises(RolloutRejected):
        evaluate_deployment_rollout(payload)
    with pytest.raises(RolloutRejected):
        wilson_upper_bound(0, 100, z=0.001)  # bound shrinks to estimate
    with pytest.raises(RolloutRejected):
        wilson_upper_bound(0, HUGE)
    assert evaluate_deployment_rollout(_rollout())[
        "live_trading_authorized"] is False


def test_rollout_manifest_shape_and_digest_strict():
    with pytest.raises(RolloutRejected):  # trailing newline in digest
        evaluate_deployment_rollout(_rollout(artifact={
            "digest_sha256": _DIGEST + "\n", "manifest": dict(_MANIFEST)}))
    with pytest.raises(RolloutRejected):  # non-string manifest key
        evaluate_deployment_rollout(_rollout(artifact={
            "digest_sha256": _DIGEST, "manifest": {1: "x"}}))
    deep = current = {}
    for _ in range(60):
        current["n"] = {}
        current = current["n"]
    with pytest.raises(RolloutRejected):  # nesting, not RecursionError
        evaluate_deployment_rollout(_rollout(artifact={
            "digest_sha256": _DIGEST, "manifest": deep}))


# --- System 63: venue intelligence ---------------------------------------

def _venue(name="a", **overrides):
    row = {"venue": name, "bid": 99.9, "ask": 100.1, "taker_fee_bps": 2.0,
           "latency_p50_ms": 5, "latency_p95_ms": 20,
           "depth_quantity": 1000, "fill_ratio": 0.98,
           "adverse_selection_bps": 0.3, "quote_age_seconds": 1,
           "uptime_ratio": 0.999}
    row.update(overrides)
    return row


def test_venue_huge_and_unbounded_inputs_rejected():
    for override in ({"bid": HUGE}, {"taker_fee_bps": 1e308},
                     {"latency_p95_ms": 1e308},
                     {"adverse_selection_bps": HUGE},
                     {"venue": "a\nb"}):
        with pytest.raises(VenueRejected):
            compare_venues([_venue(**override)])
    with pytest.raises(VenueRejected):  # staleness budget defeats stale check
        compare_venues([_venue(quote_age_seconds=99999)],
                       max_quote_age_seconds=1e9)
    out = compare_venues([_venue()])
    assert math.isfinite(out["venues"][0]["effective_cost_bps"])
    assert out["live_trading_authorized"] is False


# --- System 63: venue path engine ----------------------------------------

def _edge(src, dst, p95, **kw):
    return {"from": src, "to": dst, "latency_p50_ms": p95 / 2,
            "latency_p95_ms": p95, "jitter_ms": kw.get("jitter", 0.0),
            "packet_loss_ratio": kw.get("loss", 0.0),
            "uptime_ratio": kw.get("uptime", 1.0),
            "utilisation_ratio": kw.get("utilisation", 0.0)}


def test_zero_reliability_edge_is_not_a_path():
    edges = [_edge("src", "x", 1, uptime=0.0),
             _edge("src", "y", 1, loss=1.0),
             _edge("src", "z", 50)]
    assert best_network_path(edges, source="src", target="x")[
        "reachable"] is False
    assert best_network_path(edges, source="src", target="y")[
        "unusable_edges_excluded"] == 2
    assert best_network_path(edges, source="src", target="z")[
        "reachable"] is True


def test_equal_cost_path_tiebreak_is_order_independent():
    edges = [_edge("src", "b", 10), _edge("b", "x", 10),
             _edge("src", "a", 10), _edge("a", "x", 10)]
    forward = best_network_path(edges, source="src", target="x")
    reversed_order = best_network_path(
        list(reversed(edges)), source="src", target="x")
    assert forward["path"] == reversed_order["path"] == ["src", "a", "x"]


def test_history_far_future_timestamps_do_not_nan():
    base = 253_402_300_799 - 7200
    out = venue_history_stats([
        {"timestamp_epoch_seconds": base + i * 3600, "latency_p95_ms": 10,
         "cost_bps": 2 + 2 * i, "success": True} for i in range(3)])
    assert out["cost_trend_bps_per_hour"] == pytest.approx(2.0)
    with pytest.raises(VenuePathRejected):
        venue_history_stats([{
            "timestamp_epoch_seconds": HUGE, "latency_p95_ms": 1,
            "cost_bps": 1, "success": True}])


def _history(costs=(2, 3, 4), successes=(True, True, True), last=10_000):
    return [{"timestamp_epoch_seconds": last - 7200 + i * 3600,
             "latency_p95_ms": 10, "cost_bps": costs[i],
             "success": successes[i]} for i in range(3)]


def _path_payload(venues, edges=None):
    return {
        "source": "src", "order_size": 100, "max_venue_share": 0.6,
        "edges": edges or [_edge("src", "venue-x", 10),
                           _edge("src", "venue-y", 10)],
        "circuit": {"failure_threshold": 3, "cooldown_seconds": 300,
                    "now_epoch_seconds": 10_000},
        "min_history_observations": 3, "max_history_age_seconds": 3600,
        "venues": venues,
    }


def _path_venue(name, cost, **kw):
    return {"venue": name, "cost_bps": cost, "depth_quantity": 100,
            "consecutive_failures": 0, "last_failure_epoch_seconds": None,
            "history": kw.get("history", _history())}


def test_stale_cheap_cost_ranked_on_history_ewma():
    # venue-x claims 0.1bps but its history EWMA is 3.25bps; venue-y
    # honestly claims 3bps with cheap history. y must fill first.
    payload = _path_payload([
        _path_venue("venue-x", 0.1),
        _path_venue("venue-y", 3.0, history=_history(costs=(1, 1, 1)))])
    out = evaluate_venue_path_intelligence(payload)
    rows = {r["venue"]: r for r in out["venues"]}
    assert rows["venue-x"]["effective_cost_bps"] == pytest.approx(3.25)
    alloc = {a["venue"]: a for a in out["split_plan"]["allocations"]}
    assert alloc["venue-y"]["allocated_quantity"] == 60.0
    assert out["live_trading_authorized"] is False
    assert out["routed"] is False


def test_low_reliability_and_low_availability_ineligible():
    edges = [_edge("src", "venue-x", 10, uptime=0.5),
             _edge("src", "venue-y", 10)]
    payload = _path_payload([
        _path_venue("venue-x", 5),
        _path_venue("venue-y", 5, history=_history(
            successes=(True, False, False)))], edges=edges)
    out = evaluate_venue_path_intelligence(payload)
    rows = {r["venue"]: r for r in out["venues"]}
    assert "path_reliability_below_floor" in rows["venue-x"]["reasons"]
    assert "history_availability_below_floor" in \
        rows["venue-y"]["reasons"]
    assert out["eligible_venues"] == []
    assert out["split_plan"] is None


def test_allocate_float_dust_is_fully_allocated():
    out = allocate_paper_order(
        [{"venue": "x", "cost_bps": 5, "depth_quantity": 0.1,
          "cap_multiplier": 1},
         {"venue": "y", "cost_bps": 6, "depth_quantity": 0.2,
          "cap_multiplier": 1}],
        order_size=0.3, max_venue_share=1.0)
    assert out["fully_allocated"] is True
    assert out["unfilled_quantity"] == 0.0
    with pytest.raises(VenuePathRejected):
        allocate_paper_order(
            [{"venue": "x", "cost_bps": HUGE, "depth_quantity": 1,
              "cap_multiplier": 1}], order_size=1, max_venue_share=1.0)


# --- System 63: connectivity + provider router ---------------------------

def test_unknown_rtt_does_not_score_as_zero_latency():
    known_fast = endpoint_health_score(
        {"successes": 4, "failures": 0, "ewma_rtt_ms": 10.0})
    unknown = endpoint_health_score(
        {"successes": 4, "failures": 0, "ewma_rtt_ms": None})
    huge = endpoint_health_score(
        {"successes": 4, "failures": 0, "ewma_rtt_ms": HUGE})
    assert unknown < known_fast
    assert huge == unknown
    with pytest.raises(ValueError):
        endpoint_health_score({"successes": HUGE, "failures": 0})
    with pytest.raises(ValueError):
        RateLimited(HUGE)
    with pytest.raises(ValueError):
        jittered_reconnect_delay(1, material="x", base_seconds=HUGE)


class _Adapter:
    mode = "sandbox"

    def __init__(self, bars):
        self.bars = bars
        self.calls = 0

    def fetch_bars(self, symbol, start, end):
        self.calls += 1
        if isinstance(self.bars, Exception):
            raise self.bars
        return self.bars


def _bar():
    return {"symbol": "ABC", "event_time": "2026-11-02T10:00:00Z",
            "available_at": "2026-11-02T10:00:01Z", "open": 10,
            "high": 12, "low": 9, "close": 11, "volume": 100}


def test_provider_circuit_breaker_stops_flapping_and_half_opens():
    clock = [1000.0]
    primary = _Adapter(RuntimeError("offline"))
    backup = _Adapter([_bar()])
    gateway = MarketDataGateway(
        {"primary": primary, "backup": backup},
        {"primary": "contract-a", "backup": "contract-b"})
    router = MultiProviderMarketDataRouter(
        gateway, ["primary", "backup"], failure_threshold=2,
        cooldown_seconds=60, clock=lambda: clock[0])
    for _ in range(2):
        out = router.fetch_bars("ABC", "2026-11-02T09:00:00Z",
                                "2026-11-02T11:00:00Z")
        assert out["routing"]["selected_provider"] == "backup"
    assert primary.calls == 2
    out = router.fetch_bars("ABC", "2026-11-02T09:00:00Z",
                            "2026-11-02T11:00:00Z")
    assert primary.calls == 2  # circuit open: primary not retried
    assert out["routing"]["prior_provider_failures"] == [
        {"provider": "primary", "reason": "circuit_open_cooldown"}]
    clock[0] += 61  # cooldown elapsed: one half-open trial
    router.fetch_bars("ABC", "2026-11-02T09:00:00Z",
                      "2026-11-02T11:00:00Z")
    assert primary.calls == 3
    status = {p["provider"]: p for p in router.providers()["providers"]}
    assert status["primary"]["circuit_open"] is True


def test_provider_router_input_validation_and_no_mutation():
    gateway = MarketDataGateway(
        {"one": _Adapter([_bar()])}, {"one": "contract-a"})
    router = MultiProviderMarketDataRouter(gateway, ["one"])
    with pytest.raises(ValueError):
        router.fetch_bars("", "2026-11-02T09:00:00Z",
                          "2026-11-02T11:00:00Z")
    with pytest.raises(ValueError):
        MultiProviderMarketDataRouter(gateway, ["one"] * 40)
    with pytest.raises(MarketDataUnavailable):
        MultiProviderMarketDataRouter(
            MarketDataGateway(), ["one"]).fetch_bars(
                "ABC", "2026-11-02T09:00:00Z", "2026-11-02T11:00:00Z")
