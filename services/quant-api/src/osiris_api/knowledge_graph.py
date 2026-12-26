"""System 49: dedicated knowledge-graph storage + relationship engine.

Typed nodes and weighted, provenance-carrying directed edges in SQLite
(file path or in-memory), with a relationship engine on top:

* ``neighbors`` / ``reachable`` -- bounded traversal by relation/direction;
* ``shortest_path`` -- Dijkstra over cost ``-log(weight)`` so the path
  returned is the strongest-evidence chain, with its product strength;
* ``relationship_strength`` -- strongest bounded path between two nodes;
* ``correlation_candidates`` -- node pairs sharing neighbours, scored by
  Jaccard similarity of neighbour sets (event-correlation candidates;
  a candidate is a hypothesis for review, never a causal claim);
* ``integrity_report`` -- orphans, components, relation census.

Fail closed: edges to unknown nodes, self-loops, weights outside
(0, 1], duplicate (src, dst, rel) triples, and edges without a
provenance label are all rejected whole.  Nothing here fetches data,
asserts causality, or authorizes live trading.
"""
from __future__ import annotations

import heapq
import json
import math
import sqlite3
import threading
from collections import deque
from collections.abc import Mapping
from typing import Any

SYSTEM_ID = 49
_MAX_NODES_PER_EVAL = 1000
_MAX_EDGES_PER_EVAL = 5000
_MAX_DEPTH = 10


class GraphRejected(ValueError):
    """Node, edge, or query cannot be admitted to the graph."""


def _label(value: object, field: str, *, limit: int = 200) -> str:
    if not isinstance(value, str) or not value.strip() \
            or len(value.strip()) > limit or "\n" in value or "\r" in value:
        raise GraphRejected(f"invalid_{field}")
    return value.strip()


def _weight(value: object) -> float:
    # math.isfinite(10**400) raises OverflowError: a huge int is
    # invalid input to reject, never a crash.
    try:
        finite = math.isfinite(value)  # type: ignore[arg-type]
    except (OverflowError, TypeError, ValueError):
        finite = False
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not finite or not 0 < value <= 1:
        raise GraphRejected("invalid_weight")
    return float(value)


def _depth(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or not 0 <= value <= _MAX_DEPTH:
        raise GraphRejected("invalid_max_depth")
    return value


_SCHEMA = """
CREATE TABLE IF NOT EXISTS kg_nodes (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    attrs_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kg_edges (
    src TEXT NOT NULL REFERENCES kg_nodes(id),
    dst TEXT NOT NULL REFERENCES kg_nodes(id),
    rel TEXT NOT NULL,
    weight REAL NOT NULL,
    provenance TEXT NOT NULL,
    PRIMARY KEY (src, dst, rel)
);
CREATE INDEX IF NOT EXISTS kg_edges_src ON kg_edges(src);
CREATE INDEX IF NOT EXISTS kg_edges_dst ON kg_edges(dst);
"""


class KnowledgeGraph:
    """Typed, weighted, provenance-carrying graph with a query engine."""

    def __init__(self, db_path: str | None = None):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(db_path or ":memory:",
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(_SCHEMA)
            self._db.commit()

    # -- writes ---------------------------------------------------------
    def add_node(self, node_id: str, kind: str, label: str | None = None,
                 attrs: Mapping[str, Any] | None = None) -> dict[str, Any]:
        node_id = _label(node_id, "node_id")
        kind = _label(kind, "kind", limit=64)
        label = _label(label if label is not None else node_id, "label")
        if attrs is None:
            attrs = {}
        if not isinstance(attrs, Mapping):
            raise GraphRejected("invalid_attrs")
        try:
            attrs_json = json.dumps(dict(attrs), allow_nan=False,
                                    sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise GraphRejected("invalid_attrs") from exc
        with self._lock:
            if self._db.execute("SELECT 1 FROM kg_nodes WHERE id=?",
                                (node_id,)).fetchone():
                raise GraphRejected("duplicate_node")
            self._db.execute(
                "INSERT INTO kg_nodes VALUES (?,?,?,?)",
                (node_id, kind, label, attrs_json))
            self._db.commit()
        return {"id": node_id, "kind": kind, "label": label,
                "attrs": json.loads(attrs_json)}

    def add_edge(self, src: str, dst: str, rel: str, *,
                 weight: float, provenance: str) -> dict[str, Any]:
        src = _label(src, "src")
        dst = _label(dst, "dst")
        rel = _label(rel, "rel", limit=64)
        weight = _weight(weight)
        provenance = _label(provenance, "provenance")
        if src == dst:
            raise GraphRejected("self_loop_rejected")
        with self._lock:
            for node in (src, dst):
                if not self._db.execute(
                        "SELECT 1 FROM kg_nodes WHERE id=?",
                        (node,)).fetchone():
                    raise GraphRejected(f"unknown_node:{node}")
            if self._db.execute(
                    "SELECT 1 FROM kg_edges WHERE src=? AND dst=? AND rel=?",
                    (src, dst, rel)).fetchone():
                raise GraphRejected("duplicate_edge")
            self._db.execute("INSERT INTO kg_edges VALUES (?,?,?,?,?)",
                             (src, dst, rel, weight, provenance))
            self._db.commit()
        return {"src": src, "dst": dst, "rel": rel, "weight": weight,
                "provenance": provenance}

    # -- reads ----------------------------------------------------------
    def _require_node(self, node_id: str) -> str:
        node_id = _label(node_id, "node_id")
        with self._lock:
            found = self._db.execute(
                "SELECT 1 FROM kg_nodes WHERE id=?", (node_id,)).fetchone()
        if not found:
            raise GraphRejected(f"unknown_node:{node_id}")
        return node_id

    def _edges(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM kg_edges ORDER BY src, dst, rel").fetchall()
        return [dict(r) for r in rows]

    def _adjacency(self, direction: str, rel: str | None
                   ) -> dict[str, list[dict[str, Any]]]:
        if direction not in ("out", "in", "both"):
            raise GraphRejected("invalid_direction")
        if rel is not None:
            rel = _label(rel, "rel", limit=64)
        adjacency: dict[str, list[dict[str, Any]]] = {}
        for edge in self._edges():
            if rel is not None and edge["rel"] != rel:
                continue
            if direction in ("out", "both"):
                adjacency.setdefault(edge["src"], []).append(
                    {**edge, "neighbor": edge["dst"]})
            if direction in ("in", "both"):
                adjacency.setdefault(edge["dst"], []).append(
                    {**edge, "neighbor": edge["src"]})
        return adjacency

    def neighbors(self, node_id: str, *, rel: str | None = None,
                  direction: str = "out") -> list[dict[str, Any]]:
        node_id = self._require_node(node_id)
        return sorted(self._adjacency(direction, rel).get(node_id, []),
                      key=lambda e: (-e["weight"], e["neighbor"], e["rel"]))

    def reachable(self, node_id: str, *, max_depth: int = 3,
                  rel: str | None = None,
                  direction: str = "out") -> dict[str, int]:
        """Map of node -> shortest hop distance within ``max_depth``."""
        node_id = self._require_node(node_id)
        max_depth = _depth(max_depth)
        adjacency = self._adjacency(direction, rel)
        distance = {node_id: 0}
        queue = deque([node_id])
        while queue:
            current = queue.popleft()
            if distance[current] >= max_depth:
                continue
            for edge in adjacency.get(current, []):
                nxt = edge["neighbor"]
                if nxt not in distance:
                    distance[nxt] = distance[current] + 1
                    queue.append(nxt)
        distance.pop(node_id)
        return distance

    def shortest_path(self, src: str, dst: str, *,
                      max_depth: int = _MAX_DEPTH,
                      direction: str = "out") -> dict[str, Any] | None:
        """Strongest-evidence path (max product of weights), or None."""
        src = self._require_node(src)
        dst = self._require_node(dst)
        max_depth = _depth(max_depth)
        if src == dst:
            return {"path": [src], "relations": [], "strength": 1.0,
                    "hops": 0}
        adjacency = self._adjacency(direction, None)
        # Dijkstra on cost=-log(weight); state carries hop count so the
        # depth bound is honoured even for zero-cost (weight=1) edges.
        best: dict[str, tuple[float, int]] = {src: (0.0, 0)}
        parent: dict[str, tuple[str, str]] = {}
        heap: list[tuple[float, int, str]] = [(0.0, 0, src)]
        while heap:
            cost, hops, node = heapq.heappop(heap)
            if best.get(node) != (cost, hops):
                continue
            if node == dst:
                break
            if hops >= max_depth:
                continue
            for edge in adjacency.get(node, []):
                nxt = edge["neighbor"]
                candidate = (cost - math.log(edge["weight"]), hops + 1)
                if nxt not in best or candidate < best[nxt]:
                    best[nxt] = candidate
                    parent[nxt] = (node, edge["rel"])
                    heapq.heappush(heap, (*candidate, nxt))
        if dst not in best:
            return None
        path, relations, node = [dst], [], dst
        while node != src:
            prev, rel = parent[node]
            relations.append(rel)
            path.append(prev)
            node = prev
        path.reverse()
        relations.reverse()
        return {"path": path, "relations": relations,
                "strength": math.exp(-best[dst][0]), "hops": best[dst][1]}

    def relationship_strength(self, src: str, dst: str, *,
                              max_depth: int = 4) -> dict[str, Any]:
        found = self.shortest_path(src, dst, max_depth=max_depth,
                                   direction="both")
        return {"system": SYSTEM_ID, "src": src, "dst": dst,
                "connected": found is not None,
                "strength": found["strength"] if found else 0.0,
                "path": found["path"] if found else [],
                "relations": found["relations"] if found else [],
                "causal_claim": False, "paper_only": True,
                "live_trading_authorized": False}

    def correlation_candidates(self, *, min_jaccard: float = 0.2,
                               limit: int = 50) -> list[dict[str, Any]]:
        """Pairs sharing neighbours (undirected), Jaccard-scored.

        Candidates for human/event-correlation review only; shared
        neighbours do not establish that two events are the same event.
        """
        try:
            jaccard_finite = math.isfinite(min_jaccard)  # type: ignore[arg-type]
        except (OverflowError, TypeError, ValueError):
            jaccard_finite = False
        if isinstance(min_jaccard, bool) \
                or not isinstance(min_jaccard, (int, float)) \
                or not jaccard_finite \
                or not 0 < min_jaccard <= 1:
            raise GraphRejected("invalid_min_jaccard")
        if isinstance(limit, bool) or not isinstance(limit, int) \
                or not 1 <= limit <= 500:
            raise GraphRejected("invalid_limit")
        adjacency = self._adjacency("both", None)
        neighbour_sets = {node: {e["neighbor"] for e in edges}
                          for node, edges in adjacency.items()}
        nodes = sorted(neighbour_sets)
        candidates = []
        for i, left in enumerate(nodes):
            for right in nodes[i + 1:]:
                shared = neighbour_sets[left] & neighbour_sets[right]
                if not shared:
                    continue
                union = neighbour_sets[left] | neighbour_sets[right]
                jaccard = len(shared) / len(union)
                if jaccard >= min_jaccard:
                    candidates.append({
                        "pair": [left, right], "jaccard": jaccard,
                        "shared_neighbors": sorted(shared),
                        "causal_claim": False})
        candidates.sort(key=lambda c: (-c["jaccard"], c["pair"]))
        return candidates[:limit]

    def integrity_report(self) -> dict[str, Any]:
        with self._lock:
            nodes = [dict(r) for r in self._db.execute(
                "SELECT id, kind FROM kg_nodes ORDER BY id")]
        edges = self._edges()
        adjacency = self._adjacency("both", None)
        orphans = [n["id"] for n in nodes if n["id"] not in adjacency]
        seen: set[str] = set()
        components = 0
        for node in adjacency:
            if node in seen:
                continue
            components += 1
            queue = deque([node])
            seen.add(node)
            while queue:
                for edge in adjacency.get(queue.popleft(), []):
                    if edge["neighbor"] not in seen:
                        seen.add(edge["neighbor"])
                        queue.append(edge["neighbor"])
        by_rel: dict[str, int] = {}
        by_kind: dict[str, int] = {}
        for edge in edges:
            by_rel[edge["rel"]] = by_rel.get(edge["rel"], 0) + 1
        for node in nodes:
            by_kind[node["kind"]] = by_kind.get(node["kind"], 0) + 1
        return {"system": SYSTEM_ID, "nodes": len(nodes),
                "edges": len(edges), "orphan_nodes": orphans,
                "connected_components": components + len(orphans),
                "edges_by_relation": by_rel, "nodes_by_kind": by_kind,
                "dangling_edges": 0,  # rejected at write time, by design
                "paper_only": True, "live_trading_authorized": False}


def evaluate_knowledge_graph(nodes: Any, edges: Any,
                             queries: Any = None) -> dict[str, Any]:
    """Stateless endpoint evaluation over an ephemeral in-memory graph."""
    if not isinstance(nodes, list) or not nodes \
            or len(nodes) > _MAX_NODES_PER_EVAL:
        raise GraphRejected("nodes_required")
    if not isinstance(edges, list) or len(edges) > _MAX_EDGES_PER_EVAL:
        raise GraphRejected("invalid_edges")
    if queries is None:
        queries = []
    if not isinstance(queries, list) or len(queries) > 100:
        raise GraphRejected("invalid_queries")
    graph = KnowledgeGraph()
    for node in nodes:
        if not isinstance(node, Mapping) or not {"id", "kind"} <= set(node) \
                or set(node) - {"id", "kind", "label", "attrs"}:
            raise GraphRejected("invalid_node_shape")
        graph.add_node(node["id"], node["kind"], node.get("label"),
                       node.get("attrs"))
    for edge in edges:
        if not isinstance(edge, Mapping) or set(edge) != {
                "src", "dst", "rel", "weight", "provenance"}:
            raise GraphRejected("invalid_edge_shape")
        graph.add_edge(edge["src"], edge["dst"], edge["rel"],
                       weight=edge["weight"],
                       provenance=edge["provenance"])
    answers = []
    for query in queries:
        if not isinstance(query, Mapping) \
                or query.get("type") not in ("path", "strength",
                                             "reachable", "neighbors"):
            raise GraphRejected("invalid_query_shape")
        kind = query["type"]
        if kind == "path":
            answers.append(graph.shortest_path(
                query.get("src"), query.get("dst"),
                max_depth=query.get("max_depth", _MAX_DEPTH)))
        elif kind == "strength":
            answers.append(graph.relationship_strength(
                query.get("src"), query.get("dst"),
                max_depth=query.get("max_depth", 4)))
        elif kind == "reachable":
            answers.append(graph.reachable(
                query.get("node"), max_depth=query.get("max_depth", 3),
                direction=query.get("direction", "out")))
        else:
            answers.append(graph.neighbors(
                query.get("node"), rel=query.get("rel"),
                direction=query.get("direction", "out")))
    return {"system": SYSTEM_ID, "primitive": "knowledge_graph",
            "integrity": graph.integrity_report(),
            "correlation_candidates": graph.correlation_candidates(),
            "answers": answers, "causal_claim": False,
            "mode": "paper_only", "execution_enabled": False,
            "live_trading_authorized": False}
