"""System 63 deepening: network-path + venue-history + split planning.

Beyond ``venue_intelligence`` (single-snapshot effective-cost ranking),
this engine adds three caller-supplied-data computations:

* ``best_network_path`` -- Dijkstra over directed network edges priced
  by p95 latency, jitter, an M/M/1-style queueing factor
  ``1/(1-utilisation)`` and a packet-loss penalty; saturated edges
  (utilisation >= 0.95) are excluded and a disconnected venue is
  ineligible, never assumed reachable.  Path reliability is the
  product of per-edge ``uptime * (1 - loss)``.
* ``venue_history_stats`` -- EWMA cost/latency, least-squares cost
  trend, latency coefficient of variation, availability and maximum
  observation gap over a strictly increasing time series.
* ``allocate_paper_order`` -- greedy cheapest-first split of a paper
  order across eligible venues under per-venue depth and
  concentration caps, reporting the unfilled remainder honestly.

``evaluate_venue_path_intelligence`` composes them with a circuit
breaker (consecutive failures + cooldown, caller-supplied clock):
open-circuit, unreachable, stale-history or unknown-failure-time
venues are ineligible with named reasons.  Paper-only: no venue is
contacted, nothing is routed (``routed`` always False), and the split
is a plan, not a routing decision or entitlement claim.
"""
from __future__ import annotations

import heapq
import math
import statistics
from collections.abc import Mapping
from typing import Any

SYSTEM_ID = 63
_SATURATION_UTILISATION = 0.95
_LOSS_PENALTY_MS = 1000.0
_MAX_EDGES = 500
_MAX_VENUES = 100
_MAX_HISTORY = 1000


class VenuePathRejected(ValueError):
    """Venue-path input cannot be admitted."""


def _label(value: object, field: str, *, limit: int = 64) -> str:
    if not isinstance(value, str) or not value.strip() \
            or len(value.strip()) > limit or "\n" in value or "\r" in value:
        raise VenuePathRejected(f"invalid_{field}")
    return value.strip()


def _num(value: object, field: str, *, minimum: float = 0.0,
         maximum: float | None = None, exclusive_min: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or value < minimum \
            or (exclusive_min and value == minimum) \
            or (maximum is not None and value > maximum):
        raise VenuePathRejected(f"invalid_{field}")
    return float(value)


def _int(value: object, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or value < minimum:
        raise VenuePathRejected(f"invalid_{field}")
    return value


def _exact_keys(row: Mapping[str, Any], allowed: set[str], field: str) -> None:
    if set(row) != allowed:
        raise VenuePathRejected(f"invalid_{field}_shape")


_EDGE_KEYS = {"from", "to", "latency_p50_ms", "latency_p95_ms",
              "jitter_ms", "packet_loss_ratio", "uptime_ratio",
              "utilisation_ratio"}


def _parse_edges(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw or len(raw) > _MAX_EDGES:
        raise VenuePathRejected("edges_required")
    edges, seen = [], set()
    for row in raw:
        if not isinstance(row, Mapping):
            raise VenuePathRejected("edge_must_be_object")
        _exact_keys(row, _EDGE_KEYS, "edge")
        src = _label(row["from"], "from")
        dst = _label(row["to"], "to")
        if src == dst:
            raise VenuePathRejected("self_loop_edge")
        if (src, dst) in seen:
            raise VenuePathRejected(f"duplicate_edge:{src}->{dst}")
        seen.add((src, dst))
        p50 = _num(row["latency_p50_ms"], "latency_p50_ms")
        p95 = _num(row["latency_p95_ms"], "latency_p95_ms")
        if p95 < p50:
            raise VenuePathRejected("latency_percentiles_inconsistent")
        edges.append({
            "from": src, "to": dst, "latency_p50_ms": p50,
            "latency_p95_ms": p95,
            "jitter_ms": _num(row["jitter_ms"], "jitter_ms"),
            "packet_loss_ratio": _num(row["packet_loss_ratio"],
                                      "packet_loss_ratio", maximum=1.0),
            "uptime_ratio": _num(row["uptime_ratio"], "uptime_ratio",
                                 maximum=1.0),
            "utilisation_ratio": _num(row["utilisation_ratio"],
                                      "utilisation_ratio", maximum=1.0),
        })
    return edges


def _edge_cost_ms(edge: Mapping[str, Any]) -> float | None:
    """Effective latency; None when the link is saturated."""
    utilisation = edge["utilisation_ratio"]
    if utilisation >= _SATURATION_UTILISATION:
        return None
    queueing = 1.0 / (1.0 - utilisation)
    return (edge["latency_p95_ms"] * queueing + edge["jitter_ms"]
            + _LOSS_PENALTY_MS * edge["packet_loss_ratio"])


def best_network_path(edges: Any, *, source: str,
                      target: str) -> dict[str, Any]:
    """Cheapest directed path by effective latency (Dijkstra)."""
    parsed = _parse_edges(edges)
    source = _label(source, "source")
    target = _label(target, "target")
    adjacency: dict[str, list[tuple[str, float, dict]]] = {}
    saturated = 0
    for edge in parsed:
        cost = _edge_cost_ms(edge)
        if cost is None:
            saturated += 1
            continue
        adjacency.setdefault(edge["from"], []).append(
            (edge["to"], cost, edge))
    if source == target:
        return {"source": source, "target": target, "reachable": True,
                "path": [source], "hops": 0, "effective_latency_ms": 0.0,
                "reliability": 1.0, "saturated_edges_excluded": saturated}
    dist: dict[str, float] = {source: 0.0}
    prev: dict[str, tuple[str, dict]] = {}
    heap: list[tuple[float, str]] = [(0.0, source)]
    while heap:
        cost, node = heapq.heappop(heap)
        if cost > dist.get(node, math.inf):
            continue
        if node == target:
            break
        for nxt, edge_cost, edge in adjacency.get(node, []):
            new = cost + edge_cost
            if new < dist.get(nxt, math.inf) - 1e-12:
                dist[nxt] = new
                prev[nxt] = (node, edge)
                heapq.heappush(heap, (new, nxt))
    if target not in dist:
        return {"source": source, "target": target, "reachable": False,
                "path": [], "hops": None, "effective_latency_ms": None,
                "reliability": None,
                "saturated_edges_excluded": saturated,
                "reason": "no_unsaturated_path"}
    path, reliability, node = [target], 1.0, target
    while node != source:
        node, edge = prev[node]
        reliability *= edge["uptime_ratio"] * (1.0 - edge["packet_loss_ratio"])
        path.append(node)
    path.reverse()
    return {"source": source, "target": target, "reachable": True,
            "path": path, "hops": len(path) - 1,
            "effective_latency_ms": dist[target],
            "reliability": reliability,
            "saturated_edges_excluded": saturated}


def venue_history_stats(observations: Any, *, alpha: float = 0.5
                        ) -> dict[str, Any]:
    """EWMA/trend/stability over a strictly increasing venue series."""
    alpha = _num(alpha, "alpha", exclusive_min=True, maximum=1.0)
    if not isinstance(observations, list) or not observations \
            or len(observations) > _MAX_HISTORY:
        raise VenuePathRejected("history_required")
    rows = []
    prev_ts = None
    for row in observations:
        if not isinstance(row, Mapping):
            raise VenuePathRejected("history_row_must_be_object")
        _exact_keys(row, {"timestamp_epoch_seconds", "latency_p95_ms",
                          "cost_bps", "success"}, "history_row")
        ts = _num(row["timestamp_epoch_seconds"],
                  "timestamp_epoch_seconds")
        if prev_ts is not None and ts <= prev_ts:
            raise VenuePathRejected("history_timestamps_not_increasing")
        prev_ts = ts
        if not isinstance(row["success"], bool):
            raise VenuePathRejected("invalid_success")
        rows.append({"ts": ts,
                     "latency": _num(row["latency_p95_ms"],
                                     "latency_p95_ms"),
                     "cost": _num(row["cost_bps"], "cost_bps"),
                     "success": row["success"]})
    ewma_cost = rows[0]["cost"]
    ewma_latency = rows[0]["latency"]
    for row in rows[1:]:
        ewma_cost = alpha * row["cost"] + (1 - alpha) * ewma_cost
        ewma_latency = alpha * row["latency"] + (1 - alpha) * ewma_latency
    n = len(rows)
    mean_ts = statistics.fmean(r["ts"] for r in rows)
    mean_cost = statistics.fmean(r["cost"] for r in rows)
    denom = sum((r["ts"] - mean_ts) ** 2 for r in rows)
    slope_per_second = (sum((r["ts"] - mean_ts) * (r["cost"] - mean_cost)
                            for r in rows) / denom) if denom else 0.0
    latencies = [r["latency"] for r in rows]
    mean_latency = statistics.fmean(latencies)
    cv = (statistics.pstdev(latencies) / mean_latency
          if n > 1 and mean_latency > 0 else 0.0)
    gaps = [rows[i + 1]["ts"] - rows[i]["ts"] for i in range(n - 1)]
    return {
        "observations": n,
        "availability_ratio": sum(r["success"] for r in rows) / n,
        "ewma_cost_bps": ewma_cost, "ewma_latency_p95_ms": ewma_latency,
        "cost_trend_bps_per_hour": slope_per_second * 3600.0,
        "latency_cv": cv, "max_gap_seconds": max(gaps) if gaps else 0.0,
        "last_timestamp_epoch_seconds": rows[-1]["ts"],
    }


def allocate_paper_order(venues: Any, *, order_size: float,
                         max_venue_share: float) -> dict[str, Any]:
    """Greedy cheapest-first paper split under depth/share caps."""
    order_size = _num(order_size, "order_size", exclusive_min=True)
    max_share = _num(max_venue_share, "max_venue_share",
                     exclusive_min=True, maximum=1.0)
    if not isinstance(venues, list) or not venues \
            or len(venues) > _MAX_VENUES:
        raise VenuePathRejected("venues_required")
    rows, seen = [], set()
    for row in venues:
        if not isinstance(row, Mapping):
            raise VenuePathRejected("venue_must_be_object")
        _exact_keys(row, {"venue", "cost_bps", "depth_quantity",
                          "cap_multiplier"}, "venue")
        name = _label(row["venue"], "venue")
        if name in seen:
            raise VenuePathRejected(f"duplicate_venue:{name}")
        seen.add(name)
        rows.append({
            "venue": name,
            "cost_bps": _num(row["cost_bps"], "cost_bps"),
            "depth_quantity": _num(row["depth_quantity"],
                                   "depth_quantity"),
            "cap_multiplier": _num(row["cap_multiplier"],
                                   "cap_multiplier", exclusive_min=True,
                                   maximum=1.0),
        })
    rows.sort(key=lambda r: (r["cost_bps"], r["venue"]))
    remaining, allocations = order_size, []
    for row in rows:
        cap = min(row["depth_quantity"],
                  order_size * max_share * row["cap_multiplier"])
        qty = min(cap, remaining)
        remaining -= qty
        allocations.append({**row, "cap_quantity": cap,
                            "allocated_quantity": qty,
                            "share_of_order": qty / order_size,
                            "routed": False})
    filled = order_size - remaining
    weighted = (sum(a["allocated_quantity"] * a["cost_bps"]
                    for a in allocations) / filled) if filled > 0 else None
    return {
        "order_size": order_size, "max_venue_share": max_share,
        "allocations": allocations,
        "filled_quantity": filled, "unfilled_quantity": remaining,
        "fully_allocated": remaining == 0.0,
        "weighted_average_cost_bps": weighted,
        "concentration_hhi": sum(a["share_of_order"] ** 2
                                 for a in allocations),
        "routed": False,
    }


def evaluate_venue_path_intelligence(payload: Any) -> dict[str, Any]:
    """Compose path + history + circuit breaker + paper split plan."""
    if not isinstance(payload, Mapping):
        raise VenuePathRejected("payload_must_be_object")
    _exact_keys(payload, {"source", "order_size", "max_venue_share",
                          "edges", "venues", "circuit",
                          "min_history_observations",
                          "max_history_age_seconds"}, "payload")
    source = _label(payload["source"], "source")
    order_size = _num(payload["order_size"], "order_size",
                      exclusive_min=True)
    max_share = _num(payload["max_venue_share"], "max_venue_share",
                     exclusive_min=True, maximum=1.0)
    min_history = _int(payload["min_history_observations"],
                       "min_history_observations", minimum=1)
    max_age = _num(payload["max_history_age_seconds"],
                   "max_history_age_seconds", exclusive_min=True)
    circuit = payload["circuit"]
    if not isinstance(circuit, Mapping):
        raise VenuePathRejected("invalid_circuit")
    _exact_keys(circuit, {"failure_threshold", "cooldown_seconds",
                          "now_epoch_seconds"}, "circuit")
    threshold = _int(circuit["failure_threshold"], "failure_threshold",
                     minimum=1)
    cooldown = _num(circuit["cooldown_seconds"], "cooldown_seconds")
    now = _num(circuit["now_epoch_seconds"], "now_epoch_seconds")
    _parse_edges(payload["edges"])  # validate once up front

    venues = payload["venues"]
    if not isinstance(venues, list) or not venues \
            or len(venues) > _MAX_VENUES:
        raise VenuePathRejected("venues_required")
    rows, seen, alloc_input = [], set(), []
    for row in venues:
        if not isinstance(row, Mapping):
            raise VenuePathRejected("venue_must_be_object")
        _exact_keys(row, {"venue", "cost_bps", "depth_quantity",
                          "consecutive_failures",
                          "last_failure_epoch_seconds", "history"},
                    "venue")
        name = _label(row["venue"], "venue")
        if name in seen:
            raise VenuePathRejected(f"duplicate_venue:{name}")
        seen.add(name)
        cost = _num(row["cost_bps"], "cost_bps")
        depth = _num(row["depth_quantity"], "depth_quantity")
        failures = _int(row["consecutive_failures"],
                        "consecutive_failures")
        last_failure = row["last_failure_epoch_seconds"]
        if last_failure is not None:
            last_failure = _num(last_failure,
                                "last_failure_epoch_seconds")
            if last_failure > now:
                raise VenuePathRejected("last_failure_in_future")
        reasons: list[str] = []
        circuit_state, cap_multiplier = "closed", 1.0
        if failures >= threshold:
            if last_failure is None:
                reasons.append("circuit_failure_time_unknown")
                circuit_state = "open"
            elif now - last_failure < cooldown:
                reasons.append("circuit_open_cooldown")
                circuit_state = "open"
            else:
                circuit_state, cap_multiplier = "half_open", 0.5
        path = best_network_path(payload["edges"], source=source,
                                 target=name)
        if not path["reachable"]:
            reasons.append("venue_unreachable")
        history = row["history"]
        stats = None
        if history is None:
            reasons.append("history_unknown")
        else:
            stats = venue_history_stats(history)
            if stats["observations"] < min_history:
                reasons.append("insufficient_history")
            if now - stats["last_timestamp_epoch_seconds"] > max_age:
                reasons.append("history_stale")
            if stats["last_timestamp_epoch_seconds"] > now:
                raise VenuePathRejected("history_timestamp_in_future")
        if depth <= 0:
            reasons.append("no_displayed_depth")
        eligible = not reasons
        rows.append({"venue": name, "eligible": eligible,
                     "reasons": reasons, "circuit_state": circuit_state,
                     "cap_multiplier": cap_multiplier, "path": path,
                     "history_stats": stats, "cost_bps": cost,
                     "depth_quantity": depth, "routed": False})
        if eligible:
            alloc_input.append({"venue": name, "cost_bps": cost,
                                "depth_quantity": depth,
                                "cap_multiplier": cap_multiplier})
    split = (allocate_paper_order(alloc_input, order_size=order_size,
                                  max_venue_share=max_share)
             if alloc_input else None)
    return {
        "system": SYSTEM_ID, "primitive": "venue_path_engine",
        "source": source, "venues": rows,
        "eligible_venues": [r["venue"] for r in rows if r["eligible"]],
        "split_plan": split,
        "evidence_source": "caller_supplied_unverified",
        "routed": False, "routing_authorized": False,
        "venue_contacted": False,
        "mode": "paper_only", "execution_enabled": False,
        "live_trading_authorized": False,
    }
