"""Alerts use counters from a validated local peer-metrics projection."""
from __future__ import annotations

from datetime import datetime, timezone

from osiris_api import admin_centre
from osiris_api.admin_alert_store import record_raised_alerts
from osiris_api.peer_metric_alerts import flags_from_peer_metrics
from osiris_api.p2p_local_peer_metrics import project_peer_metrics

NOW = datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc)
PEER = "12D3KooWAdminPeerMetricsExamp1e"


def _peer(**overrides):
    peer = {
        "peer_id": PEER,
        "connected": True,
        "connections": 1,
        "disconnects": 0,
        "published_messages": 2,
        "cryptographically_verified_receipts": 0,
        "unconfirmed_timeouts": 2,
        "latency_history": [{"elapsed_ms": 10, "receipt_latency_ms": 75}],
    }
    peer.update(overrides)
    return peer


def _observed(**overrides):
    body = {
        "schema": "osiris.peer-metrics.v1",
        "scope": "local-node-process",
        "latency_kind": "verified_receipt_admission_ack",
        "independent_hosts_verified": False,
        "live_execution": False,
        "peers": [_peer()],
    }
    body.update(overrides)
    return project_peer_metrics(body)


def test_timeout_count_is_copied_and_disconnects_alone_do_not_alert():
    flags = flags_from_peer_metrics(_observed())
    assert [item["kind"] for item in flags] == ["peer_receipt_timeout"]
    assert flags[0]["severity"] == "warning"
    assert flags[0]["message"] == (
        f"Peer {PEER} has 2 unconfirmed receipt timeouts since this local process started."
    )
    quiet = _observed(peers=[_peer(
        unconfirmed_timeouts=0, published_messages=1, disconnects=4, connected=False, connections=1,
    )])
    assert flags_from_peer_metrics(quiet) == []


def test_latency_threshold_uses_the_latest_real_sample():
    slow = _observed(peers=[_peer(
        unconfirmed_timeouts=0,
        published_messages=1,
        latency_history=[
            {"elapsed_ms": 10, "receipt_latency_ms": 75},
            {"elapsed_ms": 20, "receipt_latency_ms": 5000},
        ],
    )])
    flags = flags_from_peer_metrics(slow)
    assert [item["kind"] for item in flags] == ["peer_receipt_latency"]
    assert "5000 ms" in flags[0]["message"]
    assert PEER in flags[0]["message"]


def test_unconfigured_and_malformed_snapshots_do_not_invent_alerts():
    assert flags_from_peer_metrics({
        "status": "unavailable", "reason": "not_configured", "peer_count": None, "peers": None,
    }) == []
    failed = flags_from_peer_metrics({
        "status": "unavailable",
        "reason": "peer_metrics_unreachable_or_invalid",
        "peer_count": None,
        "peers": None,
    })
    assert failed[0]["kind"] == "peer_metrics_unreadable"
    assert failed[0]["key"] == "local"
    assert "0" not in failed[0]["message"]
    assert flags_from_peer_metrics({
        "status": "unavailable",
        "reason": "peer_metrics_unreachable_or_invalid",
        "peer_count": 0,
        "peers": [],
    }) == []
    poisoned = _observed()
    poisoned["live_trading_authorized"] = True
    poisoned["peers"][0]["unconfirmed_timeouts"] = 9
    assert flags_from_peer_metrics(poisoned) == []


def test_risk_status_and_durable_store_keep_the_timeout_alert(tmp_path):
    snapshot = _observed()
    risk = admin_centre.risk_status(
        feeds={"adapters": []},
        network={"ingestion_enabled": True, "outbox": {}, "local_peer_metrics": snapshot},
        paper={"initialized": True, "source_ledger": "legacy"},
        now=NOW,
    )
    kinds = [flag["kind"] for flag in risk["flags"]]
    assert kinds == ["peer_receipt_timeout"]
    assert risk["live_trading_authorized"] is False
    path = tmp_path / "alerts.sqlite3"
    history = record_raised_alerts(str(path), risk["flags"], now=NOW)
    assert history["durable"] is True
    assert history["active_count"] == 1
    stored = history["active"][0]
    assert stored["kind"] == "peer_receipt_timeout"
    assert stored["message"] == risk["flags"][0]["message"]
    assert stored["alert_id"] == f"peer_receipt_timeout:{risk['flags'][0]['key']}"
