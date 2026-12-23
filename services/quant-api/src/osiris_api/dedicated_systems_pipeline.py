"""Production wiring for dedicated Systems 38/49/56/58/61/63.

Until now these systems were only stateless dashboard evaluations over
caller-supplied snapshots (``dedicated_systems_routes``).  This module
runs them over the *real* bars/signals of a unified-pipeline run and
turns three of them into a fail-closed pre-trade gate:

- System 38 (PIT provenance): every archived bar is appended to the
  bitemporal store; the hash chain must verify, the as-of answer at
  run time must be the latest bar, and an as-of query before that
  bar was available must NOT return it (no lookahead).  Backfill
  flags (keyless bars are ingested late by construction) are
  surfaced, not hidden, and do not by themselves block paper fills.
- System 58 (formal verification): bounded model checking + property
  checks over the risk/kill-switch machine must pass.
- System 61 (model deployment/rollback): the SMA research signal is
  shadow-compared against a buy-and-hold incumbent on the same bars
  (real directional error rates) and must pass the shadow gate and
  paper-activate before any paper order; a health breach rolls back
  to the incumbent and blocks orders.

Advisory (reported, never blocking paper fills, honestly labelled):
- System 49 (knowledge graph): provider/symbol/strategy/dataset
  graph with provenance edges from this run; integrity + path query.
- System 56 (federated/distributed AI): local sharded training on
  lagged-return features from the real bars; ``distributed=false``.
- System 63 (venue intelligence): the keyless provider as a venue
  snapshot.  Latency/fill-quality are unknown for keyless bars, so
  the venue is honestly ineligible and ``routed=false``; paper fills
  happen at archived bar closes, never via venue routing.

Paper-only throughout: ``live_trading_authorized`` is always False.
Each run also records per-system health into ``systems_status`` so
the dashboard panel shows an earned last-run for these systems
instead of ``unknown`` when they ran in this process.
"""
from __future__ import annotations

import math
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from .distributed_ai_runtime import run_local_training
from .formal_verification import verify_risk_and_kill_switch
from .knowledge_graph import evaluate_knowledge_graph
from .model_rollback import ModelDeploymentController
from .pit_store import PitStore
from .venue_intelligence import compare_venues

# 70-registry id -> systems_status module id (dashboard taxonomy).
# 56/58 have no exact module-registry counterpart, so they are not
# recorded under a misleading id; their health lives in this stage
# report and the dedicated /status endpoint.
DASHBOARD_SYSTEM_IDS = {
    38: "point_in_time_query_engine",
    49: "financial_knowledge_graph_v2",
    61: "model_deployment_rollback",
    63: "execution_intelligence",
}

_lock = threading.Lock()
_last_stage: dict[str, Any] | None = None


def last_dedicated_stage() -> dict[str, Any] | None:
    with _lock:
        return None if _last_stage is None else dict(_last_stage)


def _record_dashboard_health(systems: dict[str, dict], at: datetime) -> None:
    try:
        from .systems_status import record_run
    except Exception:  # dashboard taxonomy unavailable: stage still valid
        return
    for system_id, module_id in DASHBOARD_SYSTEM_IDS.items():
        entry = systems.get(str(system_id))
        if entry is None:
            continue
        health = "healthy" if entry.get("status") in (
            "ok", "pass", "paper_active") else "degraded"
        try:
            record_run(module_id, health, at=at,
                       detail=f"dedicated pipeline gate: {entry.get('status')}")
        except ValueError:
            continue


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _pit_stage(provider: str, symbol: str, bars: list[dict],
               now: datetime) -> dict[str, Any]:
    store = PitStore()
    dataset = "keyless_bars"
    for bar in bars:
        event = _parse_time(bar.get("event_time"))
        available = _parse_time(bar.get("available_at")) or event
        if event is None or available is None:
            return {"system": 38, "status": "rejected",
                    "reason": "bar_event_time_unparseable"}
        if available < event:
            available = event
        ingested = max(now, available)
        store.append(
            {"dataset": dataset, "entity": symbol, "source": provider,
             "event_time": event.isoformat(),
             "available_at": available.isoformat(),
             "payload": {"close": str(bar.get("close")),
                         "volume": str(bar.get("volume"))}},
            ingested_at=ingested.isoformat())
    chain = store.verify_chain()
    latest = store.as_of(dataset, symbol, known_at=now.isoformat())
    last_event = _parse_time(bars[-1].get("event_time")) if bars else None
    # No-lookahead probe: one microsecond before the last bar became
    # available/ingested, as-of must not return that bar.
    lookahead_free = True
    if bars and last_event is not None:
        probe = store.as_of(
            dataset, symbol,
            known_at=(min(now, last_event) - timedelta(microseconds=1)
                      ).isoformat())
        lookahead_free = probe is None or \
            probe["event_time"] != last_event.isoformat()
    report = store.backfill_report(dataset)
    ok = bool(chain["pass"] and latest is not None and lookahead_free)
    return {"system": 38, "status": "ok" if ok else "rejected",
            "records": len(bars), "chain_pass": chain["pass"],
            "as_of_latest_event_time": latest["event_time"] if latest else None,
            "lookahead_free": lookahead_free,
            "backfilled_records": report["backfilled_records"],
            "backfill_by_flag": report["by_flag"],
            "vendor_rights_verified": False,
            "live_trading_authorized": False}


def _graph_stage(provider: str, symbol: str, signals: list[dict],
                 archive_head: str) -> dict[str, Any]:
    confidence = (sum(s["confidence"] for s in signals) / len(signals)
                  if signals else 0.5)
    result = evaluate_knowledge_graph(
        [{"id": f"provider:{provider}", "kind": "data_provider"},
         {"id": f"symbol:{symbol}", "kind": "instrument"},
         {"id": "strategy:unified-sma-crossover", "kind": "strategy"},
         {"id": "dataset:keyless_bars", "kind": "dataset"},
         {"id": "venue:paper", "kind": "venue"}],
        [{"src": f"provider:{provider}", "dst": "dataset:keyless_bars",
          "rel": "supplies", "weight": 1.0,
          "provenance": f"keyless-archive:{archive_head}"},
         {"src": "dataset:keyless_bars", "dst": f"symbol:{symbol}",
          "rel": "covers", "weight": 1.0,
          "provenance": f"keyless-archive:{archive_head}"},
         {"src": "strategy:unified-sma-crossover",
          "dst": f"symbol:{symbol}", "rel": "signals_on",
          "weight": round(confidence, 6),
          "provenance": "unified-pipeline-signal-stage"},
         {"src": "strategy:unified-sma-crossover", "dst": "venue:paper",
          "rel": "paper_executes_on", "weight": 1.0,
          "provenance": "paper-only-no-routing"}],
        [{"type": "path", "src": f"provider:{provider}",
          "dst": f"symbol:{symbol}"},
         {"type": "strength", "src": "strategy:unified-sma-crossover",
          "dst": "venue:paper"}])
    integrity = result["integrity"]
    healthy = not integrity["orphan_nodes"] and \
        integrity["dangling_edges"] == 0
    return {"system": 49, "status": "ok" if healthy else "degraded", "integrity": integrity,
            "correlation_candidates": result["correlation_candidates"],
            "answers": result["answers"], "causal_claim": False,
            "live_trading_authorized": False}


def _training_stage(closes: list[Decimal]) -> dict[str, Any]:
    returns = [math.log(float(closes[i] / closes[i - 1]))
               for i in range(1, len(closes)) if closes[i - 1] > 0]
    if len(returns) < 6:
        return {"system": 56, "status": "skipped_insufficient_bars",
                "returns": len(returns), "distributed": False,
                "live_trading_authorized": False}
    rows = [[returns[i - 1], abs(returns[i - 1])] for i in range(1, len(returns))]
    targets = [returns[i] for i in range(1, len(returns))]
    result = run_local_training({
        "workers": 2, "rounds": 3, "learning_rate": 0.1,
        "max_restarts": 1, "rows": rows, "targets": targets})
    return {"system": 56,
            "status": "ok" if result.get("status") == "completed"
            else str(result.get("status", "degraded")),
            "training": {k: result.get(k) for k in (
                "status", "workers", "rounds_completed", "initial_loss",
                "final_loss", "synthetic_data", "distributed",
                "execution_scope")},
            "feature_basis": "lagged log-return + |lagged log-return| "
                             "from archived keyless bars",
            "live_trading_authorized": False}


def _rollback_stage(closes: list[Decimal], signals: list[dict],
                    latency_ms: float) -> dict[str, Any]:
    # Real directional error rates on identical bars: candidate = SMA
    # signal side vs next-bar move; incumbent = always-long.
    cand_errors = cand_samples = 0
    for signal in signals:
        idx = signal.get("bar_index")
        if isinstance(idx, int) and 0 <= idx < len(closes) - 1:
            up = closes[idx + 1] > closes[idx]
            cand_samples += 1
            if (signal["side"] == "buy") != up:
                cand_errors += 1
    moves = [closes[i + 1] > closes[i] for i in range(len(closes) - 1)]
    incumbent_error = (sum(1 for up in moves if not up) / len(moves)
                       if moves else 0.5)
    candidate_error = (cand_errors / cand_samples if cand_samples
                       else incumbent_error)
    samples = max(cand_samples, len(moves))
    if cand_samples == 0:
        # No signal to shadow-compare: nothing will be ordered, so the
        # gate passes honestly as not-applicable, not as a fake pass.
        return {"system": 61, "status": "paper_active",
                "shadow": {"passed": True, "samples": 0,
                           "reasons": [],
                           "basis": "no_signal_shadow_not_applicable"},
                "active_version": "unified-sma-crossover-v1",
                "production_deployment_authorized": False,
                "live_trading_authorized": False}
    controller = ModelDeploymentController(
        max_error_rate=0.65, max_degradation=0.10,
        max_latency_p95_ms=60_000.0, breach_windows=2,
        min_shadow_samples=3)
    controller.register("buy-and-hold-incumbent",
                        baseline_error_rate=incumbent_error)
    controller.register("unified-sma-crossover-v1",
                        baseline_error_rate=candidate_error)
    controller.activate_paper("buy-and-hold-incumbent")
    shadow = controller.shadow_compare(
        "unified-sma-crossover-v1", "buy-and-hold-incumbent",
        samples=samples, candidate_error_rate=candidate_error,
        incumbent_error_rate=incumbent_error,
        candidate_latency_p95_ms=latency_ms,
        incumbent_latency_p95_ms=latency_ms)
    evidence = shadow["shadow"]
    if not evidence["passed"]:
        return {"system": 61, "status": "rejected", "shadow": evidence,
                "active_version": "buy-and-hold-incumbent",
                "audit_chain_valid": controller.verify_audit_chain(),
                "production_deployment_authorized": False,
                "live_trading_authorized": False}
    controller.activate_paper("unified-sma-crossover-v1")
    health = controller.observe_health(
        "unified-sma-crossover-v1", error_rate=candidate_error,
        latency_p95_ms=latency_ms)
    rolled_back = health.get("active_version") != "unified-sma-crossover-v1"
    return {"system": 61,
            "status": "rolled_back" if rolled_back else "paper_active",
            "shadow": evidence, "health": health,
            "error_basis": "directional next-bar error on archived bars; "
                           "incumbent is always-long on identical bars",
            "audit_chain_valid": controller.verify_audit_chain(),
            "production_deployment_authorized": False,
            "live_trading_authorized": False}


def _venue_stage(provider: str, bars: list[dict], fee_bps: Decimal,
                 quantity: Decimal, now: datetime) -> dict[str, Any]:
    last = bars[-1] if bars else {}
    close = float(last.get("close") or 0)
    event = _parse_time(last.get("event_time"))
    age = max(0.0, (now - event).total_seconds()) if event else 0.0
    result = compare_venues(
        [{"venue": provider, "bid": close, "ask": close,
          "taker_fee_bps": float(fee_bps),
          "depth_quantity": float(last.get("volume") or 0),
          "quote_age_seconds": age}],
        order_size=float(quantity), max_quote_age_seconds=3600.0)
    return {"system": 63,
            "status": "ok" if result["eligible_count"] else "degraded",
            "venues": result["venues"],
            "best_venue": result["best_venue"],
            "ineligibility_is_expected": "keyless bars carry no latency "
            "or fill-quality data; unknown quality is never assumed good",
            "routed": False, "routing_authorized": False,
            "live_trading_authorized": False}


def run_dedicated_systems_stage(
    *, provider: str, symbol: str, bars: list[dict],
    closes: list[Decimal], signals: list[dict], fee_bps: Decimal,
    quantity: Decimal, archive_head: str = "empty",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run Systems 38/49/56/58/61/63 over one pipeline run's real data.

    ``gate_passed`` is False (fail-closed: no paper orders) when the
    PIT chain/lookahead check, formal verification, or the model
    shadow/rollback gate fails.  Advisory systems never block.
    """
    started = time.perf_counter()
    now = now or datetime.now(UTC)
    systems: dict[str, dict] = {}
    reasons: list[str] = []

    systems["38"] = _pit_stage(provider, symbol, bars, now)
    if systems["38"]["status"] != "ok":
        reasons.append("system38_pit_provenance_failed")
    systems["49"] = _graph_stage(provider, symbol, signals, archive_head)
    systems["56"] = _training_stage(closes)
    formal = verify_risk_and_kill_switch(samples=500)
    systems["58"] = {"system": 58,
                     "status": "pass" if formal["pass"] else "rejected",
                     "pass": formal["pass"],
                     "proof_kind": formal["proof_kind"],
                     "unbounded_proof": False,
                     "production_certification": False,
                     "live_trading_authorized": False}
    if not formal["pass"]:
        reasons.append("system58_formal_verification_failed")
    latency_ms = (time.perf_counter() - started) * 1000.0
    systems["61"] = _rollback_stage(closes, signals, latency_ms)
    if systems["61"]["status"] != "paper_active":
        reasons.append("system61_model_gate_failed")
    systems["63"] = _venue_stage(provider, bars, fee_bps, quantity, now)

    stage = {
        "stage": "dedicated_systems_gate",
        "status": "ok" if not reasons else "rejected",
        "gate_passed": not reasons,
        "gate_reasons": reasons,
        "gating_systems": [38, 58, 61],
        "advisory_systems": [49, 56, 63],
        "systems": systems,
        "paper_only": True, "live_trading_authorized": False,
        "ran_at": now.isoformat(),
    }
    global _last_stage
    with _lock:
        _last_stage = stage
    _record_dashboard_health(systems, now)
    return stage
