"""Windowed peer-telemetry deltas and alerts (systems 42/51/67).

``peer_metric_alerts`` reads cumulative counters, so a timeout alert raised
once stays raised until the node restarts and says nothing about *when* the
timeouts happened. This module diffs two validated local peer-metrics
snapshots: per-peer counter deltas over the window, counter-reset (node
restart) detection instead of negative rates, and alerts on what changed in
the window. Malformed input yields no deltas and no alerts rather than
fabricated counts. Local-process scope only; nothing here proves an
independent host or authorizes live trading.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from typing import Any

SCHEMA = "osiris.peer-telemetry-window.v1"
COUNTERS = (
    "connections",
    "disconnects",
    "published_messages",
    "cryptographically_verified_receipts",
    "unconfirmed_timeouts",
)
MAX_PEERS = 256
DISCONNECT_STORM_DELTA = 5
RECEIPT_COLLAPSE_MIN_PUBLISHED = 10
RECEIPT_COLLAPSE_MAX_SUCCESS_RATIO = 0.5
_MAX_COUNTER = 2**64 - 1


def _counter(value: Any) -> int | None:
    if type(value) is not int or not 0 <= value <= _MAX_COUNTER:
        return None
    return value


def _validated_peers(snapshot: Any) -> dict[str, dict[str, Any]] | None:
    """Return peers by id only for a strictly shaped observed snapshot."""
    if not isinstance(snapshot, Mapping):
        return None
    if (
        snapshot.get("status") != "observed"
        or snapshot.get("scope") != "local-node-process"
        or snapshot.get("latency_kind") != "verified_receipt_admission_ack"
        or snapshot.get("independent_host_provenance_verified") is not False
        or snapshot.get("authenticated_or_attested") is not False
        or snapshot.get("live_trading_authorized") is not False
        or snapshot.get("evidence_class") != "single_process_loopback_probe"
    ):
        return None
    peers = snapshot.get("peers")
    if not isinstance(peers, list) or len(peers) > MAX_PEERS:
        return None
    if snapshot.get("peer_count") != len(peers):
        return None
    by_id: dict[str, dict[str, Any]] = {}
    for peer in peers:
        if not isinstance(peer, Mapping):
            return None
        peer_id = peer.get("peer_id")
        if (
            not isinstance(peer_id, str)
            or not peer_id
            or not peer_id.isascii()
            or len(peer_id) > 128
            or peer_id in by_id
            or type(peer.get("connected")) is not bool
        ):
            return None
        counters = {name: _counter(peer.get(name)) for name in COUNTERS}
        if any(value is None for value in counters.values()):
            return None
        if (
            counters["cryptographically_verified_receipts"]
            + counters["unconfirmed_timeouts"]
            > counters["published_messages"]
        ):
            return None
        if peer["connected"] and counters["connections"] < 1:
            return None
        history = peer.get("latency_history")
        if not isinstance(history, list) or len(history) > 60:
            return None
        latest_latency: int | None = None
        previous_elapsed = -1
        for sample in history:
            if not isinstance(sample, Mapping):
                return None
            elapsed = _counter(sample.get("elapsed_ms"))
            latency = _counter(sample.get("receipt_latency_ms"))
            if elapsed is None or latency is None or elapsed < previous_elapsed:
                return None
            previous_elapsed = elapsed
            latest_latency = latency
        by_id[peer_id] = {
            "connected": peer["connected"],
            "latest_receipt_latency_ms": latest_latency,
            **counters,
        }
    return by_id


def window_deltas(
    previous: Any, current: Any, *, elapsed_s: float
) -> dict[str, Any] | None:
    """Diff two snapshots, or return None when either is not trustworthy.

    A peer whose counters went backwards is reported under
    ``counter_reset_peers`` with no deltas: the node process restarted (or
    the counters were replaced), so window rates for it are unknown, never
    negative.
    """
    if (
        type(elapsed_s) not in (int, float)
        or not math.isfinite(elapsed_s)
        or not 0 < elapsed_s <= 86_400
    ):
        return None
    before = _validated_peers(previous)
    after = _validated_peers(current)
    if before is None or after is None:
        return None
    peers: dict[str, dict[str, Any]] = {}
    reset: list[str] = []
    for peer_id in sorted(after):
        now = after[peer_id]
        if peer_id not in before:
            peers[peer_id] = {
                "state": "new",
                "connected": now["connected"],
                "deltas": None,
                "latest_receipt_latency_ms": now["latest_receipt_latency_ms"],
            }
            continue
        was = before[peer_id]
        if any(now[name] < was[name] for name in COUNTERS):
            reset.append(peer_id)
            peers[peer_id] = {
                "state": "counter_reset",
                "connected": now["connected"],
                "deltas": None,
                "latest_receipt_latency_ms": now["latest_receipt_latency_ms"],
            }
            continue
        peers[peer_id] = {
            "state": "tracked",
            "connected": now["connected"],
            "was_connected": was["connected"],
            "deltas": {name: now[name] - was[name] for name in COUNTERS},
            "latest_receipt_latency_ms": now["latest_receipt_latency_ms"],
        }
    totals = {
        name: sum(
            peer["deltas"][name]
            for peer in peers.values()
            if peer["deltas"] is not None
        )
        for name in COUNTERS
    }
    return {
        "schema": SCHEMA,
        "scope": "local-node-process",
        "evidence_class": "single_process_loopback_probe",
        "independent_host_provenance_verified": False,
        "live_trading_authorized": False,
        "elapsed_s": float(elapsed_s),
        "peers": peers,
        "counter_reset_peers": reset,
        "departed_peers": sorted(set(before) - set(after)),
        "connected_peers": sum(1 for peer in after.values() if peer["connected"]),
        "previously_connected_peers": sum(
            1 for peer in before.values() if peer["connected"]
        ),
        "totals": totals,
    }


def _peer_key(peer_id: str) -> str:
    return hashlib.sha256(peer_id.encode("ascii")).hexdigest()


def flags_from_peer_metrics_window(
    previous: Any, current: Any, *, elapsed_s: float
) -> list[dict[str, str]]:
    """Risk flags for what changed in the window; [] on malformed input."""
    window = window_deltas(previous, current, elapsed_s=elapsed_s)
    if window is None:
        return []
    flags: list[dict[str, str]] = []
    for peer_id, peer in window["peers"].items():
        key = _peer_key(peer_id)
        if peer["state"] == "counter_reset":
            flags.append({
                "kind": "peer_metrics_counter_reset",
                "key": key,
                "severity": "warning",
                "message": (
                    f"Peer {peer_id} counters went backwards; the local node "
                    "process likely restarted and window rates are unknown."
                ),
            })
            continue
        deltas = peer["deltas"]
        if deltas is None:
            continue
        timeouts = deltas["unconfirmed_timeouts"]
        if timeouts > 0:
            flags.append({
                "kind": "peer_receipt_timeout_window",
                "key": key,
                "severity": "warning",
                "message": (
                    f"Peer {peer_id} had {timeouts} unconfirmed receipt "
                    f"timeouts in the last {window['elapsed_s']:g} seconds."
                ),
            })
        if deltas["disconnects"] >= DISCONNECT_STORM_DELTA:
            flags.append({
                "kind": "peer_disconnect_storm",
                "key": key,
                "severity": "warning",
                "message": (
                    f"Peer {peer_id} disconnected {deltas['disconnects']} "
                    f"times in the last {window['elapsed_s']:g} seconds."
                ),
            })
        published = deltas["published_messages"]
        receipts = deltas["cryptographically_verified_receipts"]
        settled = receipts + timeouts
        if (
            published >= RECEIPT_COLLAPSE_MIN_PUBLISHED
            and settled > 0
            and receipts / settled < RECEIPT_COLLAPSE_MAX_SUCCESS_RATIO
        ):
            flags.append({
                "kind": "peer_receipt_collapse",
                "key": key,
                "severity": "critical",
                "message": (
                    f"Peer {peer_id} verified only {receipts} of {settled} "
                    "settled receipts in the window; delivery is collapsing."
                ),
            })
    if (
        window["peers"]
        and window["connected_peers"] == 0
        and window["previously_connected_peers"] > 0
    ):
        flags.append({
            "kind": "all_peers_disconnected",
            "key": "local",
            "severity": "critical",
            "message": (
                "No peer is connected to the local node, though peers were "
                "connected in the previous snapshot."
            ),
        })
    flags.sort(key=lambda item: (item["kind"], item["key"]))
    return flags
