"""Advisory alerts from one validated local peer-metrics projection.

A timeout or latency alert is raised only from counters in that projection.
An opted-in probe that failed raises one observation alert and no peer counts.
An unconfigured probe raises nothing. These thresholds are local-process
advisories, not an independent-host SLO.
"""
from __future__ import annotations

import hashlib
from typing import Any, Mapping

from .peer_telemetry_window import flags_from_peer_metrics_window

__all__ = ["flags_from_peer_metrics", "flags_from_peer_metrics_window"]

# Latest verified-receipt admission latency at or above this value raises a
# warning. It is not a production service-level objective.
RECEIPT_LATENCY_ALERT_MS = 5_000

_UNREADABLE = frozenset({
    "invalid_port",
    "peer_metrics_http_error",
    "peer_metrics_payload_too_large",
    "peer_metrics_unreachable_or_invalid",
    "invalid_peer_metrics_contract",
    "invalid_peer_metrics_shape",
    "invalid_peer_metrics_identity",
    "invalid_peer_metrics_counter",
    "invalid_peer_latency_history",
    "invalid_peer_latency_sample",
    "peer_metrics_invariant_failed",
})
_COUNTERS = (
    "connections",
    "disconnects",
    "published_messages",
    "cryptographically_verified_receipts",
    "unconfirmed_timeouts",
)


def _counter(value: Any) -> int | None:
    if type(value) is not int or not 0 <= value <= 2**64 - 1:
        return None
    return value


def _peer_key(peer_id: str) -> str:
    """Durable alert keys only allow lowercase. The message keeps the peer id."""
    return hashlib.sha256(peer_id.encode("ascii")).hexdigest()


def _unreadable() -> list[dict[str, str]]:
    return [{
        "kind": "peer_metrics_unreadable",
        "key": "local",
        "severity": "warning",
        "message": "Local peer-metrics probe failed. No delivery or latency counts are available.",
    }]


def _peer_flags(peer: Mapping[str, Any]) -> list[dict[str, str]] | None:
    peer_id = peer.get("peer_id")
    if not isinstance(peer_id, str) or not peer_id.isascii() or not peer_id:
        return None
    counters = {name: _counter(peer.get(name)) for name in _COUNTERS}
    if any(value is None for value in counters.values()):
        return None
    if type(peer.get("connected")) is not bool:
        return None
    published = counters["published_messages"]
    timeouts = counters["unconfirmed_timeouts"]
    receipts = counters["cryptographically_verified_receipts"]
    connections = counters["connections"]
    if (
        not isinstance(published, int)
        or not isinstance(timeouts, int)
        or not isinstance(receipts, int)
        or not isinstance(connections, int)
    ):
        return None
    if receipts + timeouts > published:
        return None
    if peer["connected"] and connections < 1:
        return None
    history = peer.get("latency_history")
    if not isinstance(history, list) or len(history) > 60:
        return None
    previous = -1
    latest: int | None = None
    for sample in history:
        if not isinstance(sample, Mapping):
            return None
        elapsed = _counter(sample.get("elapsed_ms"))
        latency = _counter(sample.get("receipt_latency_ms"))
        if elapsed is None or latency is None or elapsed < previous:
            return None
        previous = elapsed
        latest = latency
    flags: list[dict[str, str]] = []
    key = _peer_key(peer_id)
    if timeouts > 0:
        flags.append({
            "kind": "peer_receipt_timeout",
            "key": key,
            "severity": "warning",
            "message": (
                f"Peer {peer_id} has {timeouts} unconfirmed receipt timeouts "
                "since this local process started."
            ),
        })
    if latest is not None and latest >= RECEIPT_LATENCY_ALERT_MS:
        flags.append({
            "kind": "peer_receipt_latency",
            "key": key,
            "severity": "warning",
            "message": (
                f"Peer {peer_id} latest verified-receipt latency is {latest} ms, "
                f"at or above the local advisory threshold of {RECEIPT_LATENCY_ALERT_MS} ms."
            ),
        })
    return flags


def flags_from_peer_metrics(snapshot: Any) -> list[dict[str, str]]:
    """Return risk flags. Malformed observed input yields no counter alerts."""
    if not isinstance(snapshot, Mapping):
        return []
    status = snapshot.get("status")
    if status == "unavailable":
        reason = snapshot.get("reason")
        if reason == "not_configured" or reason not in _UNREADABLE:
            return []
        if snapshot.get("peer_count") is not None or snapshot.get("peers") is not None:
            return []
        return _unreadable()
    if status != "observed":
        return []
    if (
        snapshot.get("scope") != "local-node-process"
        or snapshot.get("latency_kind") != "verified_receipt_admission_ack"
        or snapshot.get("independent_host_provenance_verified") is not False
        or snapshot.get("authenticated_or_attested") is not False
        or snapshot.get("live_trading_authorized") is not False
        or snapshot.get("evidence_class") != "single_process_loopback_probe"
    ):
        return []
    peers = snapshot.get("peers")
    if not isinstance(peers, list) or snapshot.get("peer_count") != len(peers):
        return []
    flags: list[dict[str, str]] = []
    for peer in peers:
        if not isinstance(peer, Mapping):
            return []
        peer_flags = _peer_flags(peer)
        if peer_flags is None:
            return []
        flags.extend(peer_flags)
    flags.sort(key=lambda item: (item["kind"], item["key"]))
    return flags
