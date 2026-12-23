"""Windowed telemetry deltas, alerts, and advisory reputation."""
from __future__ import annotations

import pytest

from osiris_api.peer_metric_alerts import flags_from_peer_metrics_window
from osiris_api.peer_reputation import update_reputation
from osiris_api.peer_telemetry_window import window_deltas

PEER = "12D3KooWWindowPeerExample1111"
OTHER = "12D3KooWWindowPeerExample2222"


def _peer(peer_id=PEER, **overrides):
    peer = {
        "peer_id": peer_id,
        "connected": True,
        "connections": 1,
        "disconnects": 0,
        "published_messages": 0,
        "cryptographically_verified_receipts": 0,
        "unconfirmed_timeouts": 0,
        "latency_history": [],
    }
    peer.update(overrides)
    return peer


def _snapshot(peers):
    return {
        "status": "observed",
        "scope": "local-node-process",
        "latency_kind": "verified_receipt_admission_ack",
        "independent_host_provenance_verified": False,
        "authenticated_or_attested": False,
        "live_trading_authorized": False,
        "evidence_class": "single_process_loopback_probe",
        "peer_count": len(peers),
        "peers": peers,
    }


def test_window_deltas_and_timeout_alert_only_for_new_timeouts():
    before = _snapshot([_peer(published_messages=5, unconfirmed_timeouts=5)])
    after = _snapshot([_peer(published_messages=5, unconfirmed_timeouts=5)])
    # Cumulative alert would stay raised; the window correctly stays quiet.
    assert flags_from_peer_metrics_window(before, after, elapsed_s=60) == []
    worse = _snapshot([_peer(published_messages=8, unconfirmed_timeouts=8)])
    flags = flags_from_peer_metrics_window(after, worse, elapsed_s=60)
    assert [flag["kind"] for flag in flags] == ["peer_receipt_timeout_window"]
    window = window_deltas(after, worse, elapsed_s=60)
    assert window["totals"]["unconfirmed_timeouts"] == 3
    assert window["live_trading_authorized"] is False


def test_counter_reset_is_restart_signal_not_negative_rate():
    before = _snapshot([_peer(connections=9, published_messages=50,
                               cryptographically_verified_receipts=50)])
    after = _snapshot([_peer(connections=1, published_messages=1)])
    window = window_deltas(before, after, elapsed_s=30)
    assert window["counter_reset_peers"] == [PEER]
    assert window["peers"][PEER]["deltas"] is None
    flags = flags_from_peer_metrics_window(before, after, elapsed_s=30)
    assert [flag["kind"] for flag in flags] == ["peer_metrics_counter_reset"]


def test_disconnect_storm_receipt_collapse_and_all_disconnected():
    before = _snapshot([_peer(), _peer(OTHER)])
    after = _snapshot([
        _peer(connected=False, disconnects=6, published_messages=20,
              cryptographically_verified_receipts=4, unconfirmed_timeouts=16),
        _peer(OTHER, connected=False),
    ])
    kinds = [flag["kind"] for flag in
             flags_from_peer_metrics_window(before, after, elapsed_s=120)]
    assert kinds == [
        "all_peers_disconnected",
        "peer_disconnect_storm",
        "peer_receipt_collapse",
        "peer_receipt_timeout_window",
    ]


def test_malformed_snapshot_yields_no_deltas_or_alerts():
    good = _snapshot([_peer()])
    forged = _snapshot([_peer()])
    forged["live_trading_authorized"] = True
    assert window_deltas(good, forged, elapsed_s=60) is None
    assert flags_from_peer_metrics_window(good, forged, elapsed_s=60) == []
    assert window_deltas(good, good, elapsed_s=0) is None


def _window(peer_id=PEER, **deltas):
    base = {
        "connections": 0,
        "disconnects": 0,
        "published_messages": 0,
        "cryptographically_verified_receipts": 0,
        "unconfirmed_timeouts": 0,
    }
    base.update(deltas)
    return {
        "schema": "osiris.peer-telemetry-window.v1",
        "scope": "local-node-process",
        "independent_host_provenance_verified": False,
        "live_trading_authorized": False,
        "peers": {peer_id: {
            "state": "tracked",
            "connected": True,
            "deltas": base,
            "latest_receipt_latency_ms": None,
        }},
    }


def test_reputation_quarantines_with_hysteresis_and_never_admits():
    state = None
    for _ in range(2):
        result = update_reputation(state, _window(unconfirmed_timeouts=10))
        state = result["state"]
    assert result["quarantine_recommended_peers"] == [PEER]
    assert result["recommendations"][0]["action"] == "quarantine"
    assert result["admits_peer"] is False
    assert result["live_trading_authorized"] is False
    # One good window is not enough to clear quarantine (release at 400).
    result = update_reputation(
        state, _window(cryptographically_verified_receipts=10))
    assert result["recommendations"][0]["action"] == "keep_quarantine"
    state = result["state"]
    actions = []
    for _ in range(16):
        result = update_reputation(
            state, _window(cryptographically_verified_receipts=10))
        state = result["state"]
        actions.append(result["recommendations"][0]["action"])
    assert result["quarantine_recommended_peers"] == []
    assert "release_quarantine" in actions


def test_reputation_reset_window_changes_no_score_and_bad_state_raises():
    window = _window(unconfirmed_timeouts=10)
    window["peers"][PEER]["state"] = "counter_reset"
    window["peers"][PEER]["deltas"] = None
    result = update_reputation(None, window)
    assert result["state"][PEER]["score"] == 500
    assert result["recommendations"][0]["action"] == "none"
    with pytest.raises(ValueError, match="invalid_peer_reputation_state"):
        update_reputation({PEER: {"score": "high"}}, _window())
    forged = _window()
    forged["live_trading_authorized"] = True
    with pytest.raises(ValueError, match="invalid_peer_telemetry_window"):
        update_reputation(None, forged)
