"""Advisory peer reputation from windowed telemetry (system 42).

The Rust node keeps its own trust score internally; the Python control plane
only saw cumulative counters and one-shot alerts, so nothing here could rank
peers or recommend quarantine from observed delivery behaviour. This module
folds one ``peer_telemetry_window`` result into a bounded reputation state
with the same score band and hysteresis as ``services/p2p-node/src/
peer_trust.rs`` (neutral 500, quarantine at 200, release at 400).

Reputation is advisory only: a recommendation can suggest quarantining a
peer, it never admits one, never overrides revocation or the allowlist, and
never authorizes live trading. Counter-reset and new peers earn neither
credit nor penalty from a window whose rates are unknown.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

SCHEMA = "osiris.peer-reputation.v1"
SCORE_MIN = 0
SCORE_MAX = 1000
SCORE_NEUTRAL = 500
QUARANTINE_AT = 200
RELEASE_AT = 400
MAX_TRACKED_PEERS = 256
DECAY_STEP = 10
RECEIPT_CREDIT = 2
MAX_RECEIPT_CREDIT_PER_WINDOW = 20
TIMEOUT_PENALTY = 20
MAX_TIMEOUT_PENALTY_PER_WINDOW = 200
DISCONNECT_PENALTY = 8
MAX_DISCONNECT_PENALTY_PER_WINDOW = 80
LATENCY_PENALTY = 10
LATENCY_PENALTY_THRESHOLD_MS = 5_000
_STATE_KEYS = frozenset({"score", "quarantine_recommended", "windows_seen"})


def _valid_state(value: Any) -> dict[str, dict[str, Any]]:
    if value is None:
        return {}
    if not isinstance(value, Mapping) or len(value) > MAX_TRACKED_PEERS:
        raise ValueError("invalid_peer_reputation_state")
    state: dict[str, dict[str, Any]] = {}
    for peer_id, record in value.items():
        if (
            not isinstance(peer_id, str)
            or not peer_id
            or not peer_id.isascii()
            or len(peer_id) > 128
            or not isinstance(record, Mapping)
            or set(record) != _STATE_KEYS
            or type(record["score"]) is not int
            or not SCORE_MIN <= record["score"] <= SCORE_MAX
            or type(record["quarantine_recommended"]) is not bool
            or type(record["windows_seen"]) is not int
            or record["windows_seen"] < 0
        ):
            raise ValueError("invalid_peer_reputation_state")
        state[peer_id] = dict(record)
    return state


def _window_peers(window: Any) -> Mapping[str, Any]:
    if (
        not isinstance(window, Mapping)
        or window.get("schema") != "osiris.peer-telemetry-window.v1"
        or window.get("scope") != "local-node-process"
        or window.get("independent_host_provenance_verified") is not False
        or window.get("live_trading_authorized") is not False
        or not isinstance(window.get("peers"), Mapping)
        or len(window["peers"]) > MAX_TRACKED_PEERS
    ):
        raise ValueError("invalid_peer_telemetry_window")
    return window["peers"]


def _delta(deltas: Any, name: str) -> int:
    if not isinstance(deltas, Mapping):
        raise ValueError("invalid_peer_telemetry_window")
    value = deltas.get(name)
    if type(value) is not int or value < 0:
        raise ValueError("invalid_peer_telemetry_window")
    return value


def update_reputation(state: Any, window: Any) -> dict[str, Any]:
    """Fold one telemetry window into reputation state (pure, fail-closed).

    Returns the new state plus per-peer recommendations. Malformed state or
    window raises instead of silently resetting scores, so a corrupt input
    cannot launder a quarantined peer back to neutral.
    """
    current = _valid_state(state)
    peers = _window_peers(window)
    recommendations: list[dict[str, Any]] = []
    for peer_id in sorted(peers):
        peer = peers[peer_id]
        if (
            not isinstance(peer_id, str)
            or not peer_id
            or not peer_id.isascii()
            or len(peer_id) > 128
            or not isinstance(peer, Mapping)
        ):
            raise ValueError("invalid_peer_telemetry_window")
        record = current.get(peer_id)
        if record is None:
            if len(current) >= MAX_TRACKED_PEERS:
                # Never evict a quarantine recommendation to make room.
                recommendations.append({
                    "peer_id": peer_id,
                    "action": "untracked_capacity",
                    "score": None,
                    "reasons": ["reputation_capacity_reached"],
                })
                continue
            record = {
                "score": SCORE_NEUTRAL,
                "quarantine_recommended": False,
                "windows_seen": 0,
            }
            current[peer_id] = record
        reasons: list[str] = []
        deltas = peer.get("deltas")
        if peer.get("state") != "tracked" or deltas is None:
            reasons.append(f"window_{peer.get('state')}_no_score_change")
        else:
            receipts = _delta(deltas, "cryptographically_verified_receipts")
            timeouts = _delta(deltas, "unconfirmed_timeouts")
            disconnects = _delta(deltas, "disconnects")
            change = (
                min(receipts * RECEIPT_CREDIT, MAX_RECEIPT_CREDIT_PER_WINDOW)
                - min(timeouts * TIMEOUT_PENALTY, MAX_TIMEOUT_PENALTY_PER_WINDOW)
                - min(
                    disconnects * DISCONNECT_PENALTY,
                    MAX_DISCONNECT_PENALTY_PER_WINDOW,
                )
            )
            latency = peer.get("latest_receipt_latency_ms")
            if latency is not None:
                if type(latency) is not int or latency < 0:
                    raise ValueError("invalid_peer_telemetry_window")
                if latency >= LATENCY_PENALTY_THRESHOLD_MS:
                    change -= LATENCY_PENALTY
                    reasons.append("receipt_latency_above_threshold")
            if timeouts:
                reasons.append("receipt_timeouts_in_window")
            if disconnects:
                reasons.append("disconnects_in_window")
            if change == 0 and record["score"] != SCORE_NEUTRAL:
                # Idle windows decay toward neutral, never past it, and a
                # quarantined peer still needs RELEASE_AT to clear.
                step = min(DECAY_STEP, abs(record["score"] - SCORE_NEUTRAL))
                change = step if record["score"] < SCORE_NEUTRAL else -step
                reasons.append("idle_decay_toward_neutral")
            record["score"] = max(
                SCORE_MIN, min(SCORE_MAX, record["score"] + change)
            )
            record["windows_seen"] += 1
        if record["quarantine_recommended"]:
            if record["score"] >= RELEASE_AT:
                record["quarantine_recommended"] = False
                action = "release_quarantine"
                reasons.append("score_recovered_to_release_threshold")
            else:
                action = "keep_quarantine"
        elif record["score"] <= QUARANTINE_AT:
            record["quarantine_recommended"] = True
            action = "quarantine"
            reasons.append("score_at_or_below_quarantine_threshold")
        else:
            action = "none"
        recommendations.append({
            "peer_id": peer_id,
            "action": action,
            "score": record["score"],
            "reasons": reasons,
        })
    return {
        "schema": SCHEMA,
        "scope": "local-node-process",
        "advisory_only": True,
        "admits_peer": False,
        "independent_host_provenance_verified": False,
        "live_trading_authorized": False,
        "state": current,
        "recommendations": recommendations,
        "quarantine_recommended_peers": sorted(
            peer_id
            for peer_id, record in current.items()
            if record["quarantine_recommended"]
        ),
    }
