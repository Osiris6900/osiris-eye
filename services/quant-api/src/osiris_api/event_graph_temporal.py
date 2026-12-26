"""System 49 (Knowledge Graph & Event Correlation) deepening.

The existing knowledge graph stores typed weighted edges and answers
path/reachability queries, but edges never age, contradictions between
sources are invisible, and a ``causes`` edge pointing backwards in time
is accepted silently.  This module evaluates a caller-supplied temporal
event graph:

* exponential decay of edge weight with age (caller half-life), so a
  stale correlation counts for less than a fresh one -- the decay is
  an uncalibrated heuristic, labelled as such;
* conflict detection: the same pair asserted as both supporting and
  contradicting, or the same (src, dst, rel) claimed by different
  provenances with materially different weights;
* temporal consistency: ``causes`` edges whose source occurred after
  the destination are reported as violations, never smoothed over;
* corroboration per event (distinct sources/provenances asserting
  support), decayed weighted degree, and connected components over
  edges whose effective weight clears a caller threshold.

Honest limits: events, sources and provenances are caller-supplied
and unverified; a ``causes`` relation is an assertion to review, never
a causal claim by this system.  Paper/research only.
"""
from __future__ import annotations

import math
from collections import deque
from datetime import datetime, timezone
from typing import Any

SYSTEM_ID = 49
MAX_EVENTS = 2_000
MAX_EDGES = 10_000
_RELATIONS = {"supports", "contradicts", "causes", "correlates",
              "mentions"}
_POSITIVE = {"supports", "causes"}
_EVENT_FIELDS = {"id", "kind", "occurred_at", "source"}
_EDGE_FIELDS = {"src", "dst", "rel", "weight", "provenance",
                "observed_at"}


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        out = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(out):
        raise ValueError(f"{name} must be a finite number")
    return out


def _label(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() \
            or len(value.strip()) > 200 or "\n" in value or "\r" in value:
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _instant(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a timezone-aware ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"{name} must be a timezone-aware ISO-8601 string") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def evaluate_temporal_event_graph(
        events: Any, edges: Any, *, now: Any,
        half_life_hours: Any = 72.0, conflict_weight_gap: Any = 0.3,
        min_effective_weight: Any = 0.05) -> dict[str, Any]:
    """Evaluate a temporal event graph. ValueError if malformed."""
    now_dt = _instant(now, "now")
    half_life = _finite(half_life_hours, "half_life_hours")
    if not 0 < half_life <= 8760:
        raise ValueError("half_life_hours must be in (0, 8760]")
    gap = _finite(conflict_weight_gap, "conflict_weight_gap")
    if not 0 < gap <= 1:
        raise ValueError("conflict_weight_gap must be in (0, 1]")
    threshold = _finite(min_effective_weight, "min_effective_weight")
    if not 0 <= threshold <= 1:
        raise ValueError("min_effective_weight must be in [0, 1]")
    if not isinstance(events, (list, tuple)) \
            or not 1 <= len(events) <= MAX_EVENTS:
        raise ValueError(f"events must be a list of 1..{MAX_EVENTS}")
    if not isinstance(edges, (list, tuple)) or len(edges) > MAX_EDGES:
        raise ValueError(f"edges must be a list of at most {MAX_EDGES}")

    nodes: dict[str, dict[str, Any]] = {}
    for i, raw in enumerate(events):
        if not isinstance(raw, dict) or set(raw) != _EVENT_FIELDS:
            raise ValueError(
                f"events[{i}] must have exactly {sorted(_EVENT_FIELDS)}")
        event_id = _label(raw["id"], f"events[{i}].id")
        if event_id in nodes:
            raise ValueError(f"duplicate event id {event_id!r}")
        occurred = _instant(raw["occurred_at"],
                            f"events[{i}].occurred_at")
        if occurred > now_dt:
            raise ValueError(f"events[{i}] occurred in the future")
        nodes[event_id] = {
            "kind": _label(raw["kind"], f"events[{i}].kind"),
            "source": _label(raw["source"], f"events[{i}].source"),
            "occurred_at": occurred,
        }

    rows: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str, str]] = set()
    for i, raw in enumerate(edges):
        if not isinstance(raw, dict) or set(raw) != _EDGE_FIELDS:
            raise ValueError(
                f"edges[{i}] must have exactly {sorted(_EDGE_FIELDS)}")
        src = _label(raw["src"], f"edges[{i}].src")
        dst = _label(raw["dst"], f"edges[{i}].dst")
        if src not in nodes or dst not in nodes:
            raise ValueError(f"edges[{i}] references an unknown event")
        if src == dst:
            raise ValueError(f"edges[{i}] is a self-loop")
        if raw["rel"] not in _RELATIONS:
            raise ValueError(
                f"edges[{i}].rel must be one of {sorted(_RELATIONS)}")
        weight = _finite(raw["weight"], f"edges[{i}].weight")
        if not 0 < weight <= 1:
            raise ValueError(f"edges[{i}].weight must be in (0, 1]")
        provenance = _label(raw["provenance"], f"edges[{i}].provenance")
        key = (src, dst, raw["rel"], provenance)
        if key in seen_edges:
            raise ValueError(f"duplicate edge {key}")
        seen_edges.add(key)
        observed = _instant(raw["observed_at"],
                            f"edges[{i}].observed_at")
        if observed > now_dt:
            raise ValueError(f"edges[{i}] observed in the future")
        age_hours = (now_dt - observed).total_seconds() / 3600.0
        try:
            exponent = age_hours / half_life
        except OverflowError:
            exponent = math.inf
        effective = 0.0 if exponent > 1074 else weight * 0.5 ** exponent
        rows.append({
            "src": src, "dst": dst, "rel": raw["rel"],
            "weight": weight, "provenance": provenance,
            "observed_at": observed,
            "age_hours": age_hours, "effective_weight": effective,
        })

    violations = [{
        "src": r["src"], "dst": r["dst"], "rel": r["rel"],
        "reason": "cause_occurred_after_effect",
    } for r in rows if r["rel"] == "causes"
        and nodes[r["src"]]["occurred_at"]
        > nodes[r["dst"]]["occurred_at"]]
    # An edge observed before either endpoint occurred is impossible
    # provenance (backdated/forecast dressed as observation).
    violations += [{
        "src": r["src"], "dst": r["dst"], "rel": r["rel"],
        "reason": "edge_observed_before_event",
    } for r in rows
        if r["observed_at"] < nodes[r["src"]]["occurred_at"]
        or r["observed_at"] < nodes[r["dst"]]["occurred_at"]]
    violations.sort(key=lambda v: (v["src"], v["dst"], v["rel"],
                                   v["reason"]))

    # Causal cycles: A causes B causes A with equal timestamps passed
    # the pairwise time check. Strongly connected components (size>1)
    # of the causes digraph are cycles however they are timestamped.
    causes_adj: dict[str, set[str]] = {e: set() for e in nodes}
    causes_rev: dict[str, set[str]] = {e: set() for e in nodes}
    for r in rows:
        if r["rel"] == "causes":
            causes_adj[r["src"]].add(r["dst"])
            causes_rev[r["dst"]].add(r["src"])
    finish_order: list[str] = []
    visited: set[str] = set()
    for start in sorted(nodes):
        if start in visited:
            continue
        stack = [(start, iter(sorted(causes_adj[start])))]
        visited.add(start)
        while stack:
            node, neighbours = stack[-1]
            advanced = False
            for nxt in neighbours:
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append((nxt, iter(sorted(causes_adj[nxt]))))
                    advanced = True
                    break
            if not advanced:
                finish_order.append(node)
                stack.pop()
    causal_cycles: list[list[str]] = []
    assigned: set[str] = set()
    for start in reversed(finish_order):
        if start in assigned:
            continue
        component, queue = [], deque([start])
        assigned.add(start)
        while queue:
            node = queue.popleft()
            component.append(node)
            for nxt in sorted(causes_rev[node]):
                if nxt not in assigned:
                    assigned.add(nxt)
                    queue.append(nxt)
        if len(component) > 1:
            causal_cycles.append(sorted(component))
    causal_cycles.sort()

    conflicts: list[dict[str, Any]] = []
    by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        by_pair.setdefault((row["src"], row["dst"]), []).append(row)
    for (src, dst), group in sorted(by_pair.items()):
        rels = {r["rel"] for r in group}
        if rels & _POSITIVE and "contradicts" in rels:
            conflicts.append({
                "src": src, "dst": dst,
                "kind": "support_and_contradiction",
                "relations": sorted(rels),
                "provenances": sorted({r["provenance"] for r in group}),
            })
    # Reverse-direction contradiction (A supports B while B
    # contradicts A) is the same dispute seen from the other end; the
    # ordered-pair scan above missed it entirely.
    ordered_conflict_pairs = {(c["src"], c["dst"]) for c in conflicts}
    by_unordered: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = tuple(sorted((row["src"], row["dst"])))
        by_unordered.setdefault(key, []).append(row)  # type: ignore[arg-type]
    for (left, right), group in sorted(by_unordered.items()):
        if (left, right) in ordered_conflict_pairs \
                or (right, left) in ordered_conflict_pairs:
            continue
        rels = {r["rel"] for r in group}
        if rels & _POSITIVE and "contradicts" in rels:
            conflicts.append({
                "src": left, "dst": right,
                "kind": "support_and_contradiction_reverse_direction",
                "relations": sorted(rels),
                "provenances": sorted({r["provenance"] for r in group}),
            })
    by_triple: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        by_triple.setdefault((row["src"], row["dst"], row["rel"]),
                             []).append(row)
    for (src, dst, rel), group in sorted(by_triple.items()):
        if len(group) < 2:
            continue
        weights = [r["weight"] for r in group]
        if max(weights) - min(weights) > gap:
            conflicts.append({
                "src": src, "dst": dst, "kind": "weight_disagreement",
                "rel": rel, "min_weight": min(weights),
                "max_weight": max(weights),
                "provenances": sorted({r["provenance"] for r in group}),
            })
    conflicts.sort(key=lambda c: (c["src"], c["dst"], c["kind"]))

    weighted_degree = {event_id: 0.0 for event_id in nodes}
    supporters: dict[str, set[str]] = {e: set() for e in nodes}
    adjacency: dict[str, set[str]] = {e: set() for e in nodes}
    # Duplicate assertions of one (src,dst,rel) by several provenances
    # are corroboration (counted below), not extra degree: summing
    # every assertion let repetition inflate weighted degree. Degree
    # and components use the strongest assertion per triple.
    strongest_by_triple: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["src"], row["dst"], row["rel"])
        if key not in strongest_by_triple or row["effective_weight"] \
                > strongest_by_triple[key]["effective_weight"]:
            strongest_by_triple[key] = row
        if row["rel"] in _POSITIVE:
            supporters[row["dst"]].add(row["provenance"])
    duplicate_assertions = len(rows) - len(strongest_by_triple)
    for row in strongest_by_triple.values():
        weighted_degree[row["src"]] += row["effective_weight"]
        weighted_degree[row["dst"]] += row["effective_weight"]
        if row["effective_weight"] >= threshold:
            adjacency[row["src"]].add(row["dst"])
            adjacency[row["dst"]].add(row["src"])
    seen: set[str] = set()
    components = 0
    for event_id in sorted(nodes):
        if event_id in seen:
            continue
        components += 1
        queue = deque([event_id])
        seen.add(event_id)
        while queue:
            for neighbour in adjacency[queue.popleft()]:
                if neighbour not in seen:
                    seen.add(neighbour)
                    queue.append(neighbour)

    strongest = sorted(
        rows, key=lambda r: (-r["effective_weight"], r["src"],
                             r["dst"], r["rel"]))[:10]
    if violations or causal_cycles:
        verdict = "temporal_violations_found"
    elif conflicts:
        verdict = "conflicts_require_review"
    elif len(nodes) < 3:
        verdict = "insufficient_data"
    else:
        verdict = "evaluated_no_conflicts"

    return {
        "system": SYSTEM_ID,
        "primitive": "temporal_event_graph",
        "events": len(nodes),
        "edges": len(rows),
        "half_life_hours": half_life,
        "strongest_effective_edges": [{
            "src": r["src"], "dst": r["dst"], "rel": r["rel"],
            "weight": r["weight"], "age_hours": r["age_hours"],
            "effective_weight": r["effective_weight"],
            "provenance": r["provenance"],
        } for r in strongest],
        "conflicts": conflicts,
        "temporal_violations": violations,
        "causal_cycles": causal_cycles,
        "duplicate_assertions": duplicate_assertions,
        "corroboration": {event_id: len(supporters[event_id])
                          for event_id in sorted(nodes)},
        "decayed_weighted_degree": {
            event_id: weighted_degree[event_id]
            for event_id in sorted(nodes)},
        "connected_components_at_threshold": components,
        "min_effective_weight": threshold,
        "verdict": verdict,
        "decay_calibrated": False,
        "thresholds_calibrated": False,
        "sources_verified": False,
        "causal_claim": False,
        "paper_only": True,
        "live_execution": False,
        "live_trading_authorized": False,
    }
