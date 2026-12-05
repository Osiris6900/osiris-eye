"""Collect the core Rust node's bounded /peer-metrics endpoint on numeric loopback."""

import ipaddress
import json
import sqlite3
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from .database import Database
from .vendors import NoRedirect

_COUNTERS = (
    "connections",
    "disconnects",
    "published_messages",
    "cryptographically_verified_receipts",
    "unconfirmed_timeouts",
)
_MAX_COUNTER = 2**64 - 1


def collect(db: Database, url: str):
    parsed = urlsplit(url)
    try:
        valid_host = parsed.hostname and ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        valid_host = False
    if (
        parsed.scheme != "http"
        or not valid_host
        or parsed.port is None
        or parsed.path != "/peer-metrics"
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise ValueError("numeric_loopback_peer_metrics_required")
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(url, timeout=3) as response:
            raw = response.read(262145)
        if len(raw) > 262144:
            raise ValueError("peer_metrics_response_too_large")
        report = json.loads(raw)
    except (OSError, UnicodeError, ValueError):
        raise ValueError("local_peer_metrics_unavailable") from None
    if (
        not isinstance(report, dict)
        or report.get("schema") != "osiris.peer-metrics.v1"
        or report.get("scope") != "local-node-process"
        or report.get("latency_kind") != "verified_receipt_admission_ack"
        or not isinstance(report.get("peers"), list)
        or len(report["peers"]) > 256
    ):
        raise ValueError("invalid_peer_metrics_contract")
    seen = set()
    for peer in report["peers"]:
        required = {
            "peer_id",
            "connected",
            "connections",
            "disconnects",
            "published_messages",
            "cryptographically_verified_receipts",
            "unconfirmed_timeouts",
            "latency_history",
        }
        if (
            not isinstance(peer, dict)
            or set(peer) != required
            or type(peer["connected"]) is not bool
        ):
            raise ValueError("invalid_peer_metrics_shape")
        pid = peer["peer_id"]
        if not isinstance(pid, str) or not pid or len(pid) > 128 or pid in seen:
            raise ValueError("invalid_peer_metrics_identity")
        seen.add(pid)
        for key in required - {"peer_id", "connected", "latency_history"}:
            if type(peer[key]) is not int or not 0 <= peer[key] <= 2**64 - 1:
                raise ValueError("invalid_peer_metrics_counter")
        history = peer["latency_history"]
        if not isinstance(history, list) or len(history) > 60:
            raise ValueError("invalid_peer_latency_history")
        previous = -1
        for sample in history:
            if (
                not isinstance(sample, dict)
                or set(sample) != {"elapsed_ms", "receipt_latency_ms"}
                or any(type(value) is not int or value < 0 for value in sample.values())
                or sample["elapsed_ms"] < previous
            ):
                raise ValueError("invalid_peer_latency_sample")
            previous = sample["elapsed_ms"]
    observation = observation_from_report(report)
    trace_id = _record_trace(db, observation)
    item = db.get("peer-telemetry", "latest")
    value = {
        "captured_ms": int(time.time() * 1000),
        "report": report,
        "observation": observation,
        "trace_id": trace_id,
        "independent_host_provenance_verified": False,
    }
    db.put("peer-telemetry", "latest", value, expected_version=item["version"] if item else 0)
    return value


def _bounded_total(peers: list, key: str) -> int:
    total = 0
    for peer in peers:
        value = peer.get(key) if isinstance(peer, dict) else None
        if type(value) is not int or not 0 <= value <= _MAX_COUNTER:
            raise ValueError("invalid_peer_metrics_counter")
        total += value
        if total > _MAX_COUNTER:
            raise ValueError("invalid_peer_metrics_counter")
    return total


def observation_from_report(report: dict) -> dict:
    """Sum a local report. The result contains no peer ids."""
    if (
        not isinstance(report, dict)
        or report.get("schema") != "osiris.peer-metrics.v1"
        or report.get("scope") != "local-node-process"
        or report.get("latency_kind") != "verified_receipt_admission_ack"
        or not isinstance(report.get("peers"), list)
    ):
        raise ValueError("invalid_peer_metrics_contract")
    peers = report["peers"]
    totals = {key: _bounded_total(peers, key) for key in _COUNTERS}
    receipts = totals["cryptographically_verified_receipts"]
    timeouts = totals["unconfirmed_timeouts"]
    if receipts + timeouts > totals["published_messages"]:
        raise ValueError("peer_metrics_invariant_failed")
    if not peers and any(totals.values()):
        raise ValueError("peer_metrics_invariant_failed")
    return {
        "schema": "osiris.peer-metrics-observation.v1",
        "peer_count": len(peers),
        "scope": "local-node-process",
        "latency_kind": "verified_receipt_admission_ack",
        "evidence_class": "single_process_loopback_probe",
        "independent_host_provenance_verified": False,
        "live_trading_authorized": False,
        **totals,
    }


def _record_trace(db: Database, observation: dict) -> str | None:
    from .observability import Observability

    try:
        return Observability(db).record_local_peer_observation(observation)
    except (ValueError, OSError, sqlite3.Error):
        return None
