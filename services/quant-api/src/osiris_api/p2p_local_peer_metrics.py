"""Read-only loopback projection of one Rust node's /peer-metrics.

Counters are whatever that process recorded from admitted connections and
cryptographically verified receipt admissions. A failed probe returns null
counts. This module does not attest independent hosts and does not authorize
live trading.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from http.client import HTTPConnection, HTTPException
from typing import Any, Mapping

from .p2p_local_health import PORT_ENV

MAX_BODY_BYTES = 262144
MAX_PEERS = 256
MAX_HISTORY = 60
MAX_COUNTER = 2**64 - 1
_PEER_ID_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{1,128}$")
_COUNTERS = (
    "connections",
    "disconnects",
    "published_messages",
    "cryptographically_verified_receipts",
    "unconfirmed_timeouts",
)
_PEER_KEYS = frozenset({"peer_id", "connected", "latency_history", *_COUNTERS})
_CONTRACT_REASONS = frozenset({
    "invalid_peer_metrics_contract",
    "invalid_peer_metrics_shape",
    "invalid_peer_metrics_identity",
    "invalid_peer_metrics_counter",
    "invalid_peer_latency_history",
    "invalid_peer_latency_sample",
    "peer_metrics_invariant_failed",
})
REVIEW_SCHEMA = "osiris.peer-metrics-snapshot-review.v1"
_REVIEW_LIMITATION = (
    "File validation checks the counter contract only. "
    "It does not prove which host produced the bytes, "
    "and it is not independent-host acceptance or a release-gate signoff."
)


def _unavailable(reason: str) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "reason": reason,
        "source": "loopback_local_node",
        "scope": "local-node-process",
        "peer_count": None,
        "peers": None,
        "latency_kind": None,
        "independent_host_provenance_verified": False,
        "authenticated_or_attested": False,
        "live_trading_authorized": False,
        "evidence_class": "not_observed",
    }


def _counter(value: Any) -> int | None:
    if type(value) is not int:
        return None
    if not 0 <= value <= MAX_COUNTER:
        return None
    return value


def project_peer_metrics(value: Any) -> dict[str, Any]:
    """Accept the Rust /peer-metrics document and return a stripped projection.

    Raises ValueError with a stable reason code. Unknown peer fields are
    rejected rather than copied.
    """
    if (
        not isinstance(value, dict)
        or value.get("schema") != "osiris.peer-metrics.v1"
        or value.get("scope") != "local-node-process"
        or value.get("latency_kind") != "verified_receipt_admission_ack"
        or not isinstance(value.get("peers"), list)
        or len(value["peers"]) > MAX_PEERS
    ):
        raise ValueError("invalid_peer_metrics_contract")
    if "independent_hosts_verified" in value and value["independent_hosts_verified"] is not False:
        raise ValueError("invalid_peer_metrics_contract")
    if "live_execution" in value and value["live_execution"] is not False:
        raise ValueError("invalid_peer_metrics_contract")
    seen: set[str] = set()
    peers: list[dict[str, Any]] = []
    for peer in value["peers"]:
        if (
            not isinstance(peer, dict)
            or set(peer) != _PEER_KEYS
            or type(peer.get("connected")) is not bool
        ):
            raise ValueError("invalid_peer_metrics_shape")
        peer_id = peer["peer_id"]
        if not isinstance(peer_id, str) or _PEER_ID_RE.fullmatch(peer_id) is None or peer_id in seen:
            raise ValueError("invalid_peer_metrics_identity")
        seen.add(peer_id)
        counters: dict[str, int] = {}
        for key in _COUNTERS:
            number = _counter(peer[key])
            if number is None:
                raise ValueError("invalid_peer_metrics_counter")
            counters[key] = number
        history = peer["latency_history"]
        if not isinstance(history, list) or len(history) > MAX_HISTORY:
            raise ValueError("invalid_peer_latency_history")
        samples: list[dict[str, int]] = []
        previous = -1
        for sample in history:
            if not isinstance(sample, dict) or set(sample) != {"elapsed_ms", "receipt_latency_ms"}:
                raise ValueError("invalid_peer_latency_sample")
            elapsed = _counter(sample["elapsed_ms"])
            latency = _counter(sample["receipt_latency_ms"])
            if elapsed is None or latency is None or elapsed < previous:
                raise ValueError("invalid_peer_latency_sample")
            previous = elapsed
            samples.append({"elapsed_ms": elapsed, "receipt_latency_ms": latency})
        if peer["connected"] and counters["connections"] < 1:
            raise ValueError("peer_metrics_invariant_failed")
        if (
            counters["cryptographically_verified_receipts"] + counters["unconfirmed_timeouts"]
            > counters["published_messages"]
        ):
            raise ValueError("peer_metrics_invariant_failed")
        peers.append({
            "peer_id": peer_id,
            "connected": peer["connected"],
            **counters,
            "latency_history": samples,
        })
    peers.sort(key=lambda item: item["peer_id"])
    return {
        "status": "observed",
        "reason": None,
        "source": "loopback_local_node",
        "scope": "local-node-process",
        "peer_count": len(peers),
        "peers": peers,
        "latency_kind": "verified_receipt_admission_ack",
        "independent_host_provenance_verified": False,
        "authenticated_or_attested": False,
        "live_trading_authorized": False,
        "evidence_class": "single_process_loopback_probe",
    }


def _port(raw_port: str | None) -> int | None:
    if raw_port is None:
        return None
    if (
        not isinstance(raw_port, str)
        or re.fullmatch(r"[1-9][0-9]{0,4}", raw_port) is None
        or int(raw_port) > 65535
    ):
        return -1
    return int(raw_port)


def read_local_peer_metrics(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """GET /peer-metrics on numeric loopback. Never follow redirects or use a URL."""
    env = os.environ if environ is None else environ
    port = _port(env.get(PORT_ENV))
    if port is None:
        return _unavailable("not_configured")
    if port < 0:
        return _unavailable("invalid_port")
    conn = HTTPConnection("127.0.0.1", port, timeout=0.3)
    try:
        conn.request("GET", "/peer-metrics")
        response = conn.getresponse()
        if response.status != 200:
            return _unavailable("peer_metrics_http_error")
        raw = response.read(MAX_BODY_BYTES + 1)
        if len(raw) > MAX_BODY_BYTES:
            return _unavailable("peer_metrics_payload_too_large")
        value = json.loads(raw)
        return project_peer_metrics(value)
    except ValueError as exc:
        code = str(exc)
        if code not in _CONTRACT_REASONS:
            code = "peer_metrics_unreachable_or_invalid"
        return _unavailable(code)
    except (OSError, HTTPException, TimeoutError, UnicodeError, json.JSONDecodeError):
        return _unavailable("peer_metrics_unreachable_or_invalid")
    finally:
        conn.close()


def review_snapshot_bytes(raw: bytes) -> dict[str, Any]:
    """Review an operator-supplied file. The result is not host provenance."""
    digest = hashlib.sha256(raw).hexdigest()
    base = {
        "schema": REVIEW_SCHEMA,
        "evidence_class": "operator_supplied_file",
        "independent_host_provenance_verified": False,
        "live_trading_authorized": False,
        "source_sha256": digest,
        "limitations": [_REVIEW_LIMITATION],
    }
    if len(raw) > MAX_BODY_BYTES:
        return {**base, "valid": False, "reason": "peer_metrics_payload_too_large", "peer_count": None}
    try:
        projected = project_peer_metrics(json.loads(raw))
    except (UnicodeError, json.JSONDecodeError):
        return {**base, "valid": False, "reason": "invalid_peer_metrics_snapshot", "peer_count": None}
    except ValueError as exc:
        code = str(exc)
        if code not in _CONTRACT_REASONS:
            code = "invalid_peer_metrics_snapshot"
        return {**base, "valid": False, "reason": code, "peer_count": None}
    return {
        **base,
        "valid": True,
        "reason": None,
        "peer_count": projected["peer_count"],
        "scope": projected["scope"],
        "latency_kind": projected["latency_kind"],
        "peers": projected["peers"],
    }
