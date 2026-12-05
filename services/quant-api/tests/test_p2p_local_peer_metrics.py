"""Loopback /peer-metrics projection. Counts come only from a validated document."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from osiris_api import admin_centre, p2p_local_peer_metrics
from osiris_api.p2p_local_peer_metrics import project_peer_metrics, read_local_peer_metrics, review_snapshot_bytes

PEER = "12D3KooWAdminPeerMetricsExamp1e"


def document(**overrides):
    body = {
        "schema": "osiris.peer-metrics.v1",
        "scope": "local-node-process",
        "latency_kind": "verified_receipt_admission_ack",
        "independent_hosts_verified": False,
        "live_execution": False,
        "peers": [{
            "peer_id": PEER,
            "connected": True,
            "connections": 2,
            "disconnects": 1,
            "published_messages": 4,
            "cryptographically_verified_receipts": 3,
            "unconfirmed_timeouts": 1,
            "latency_history": [{"elapsed_ms": 10, "receipt_latency_ms": 75}],
        }],
    }
    body.update(overrides)
    return body


def test_projection_keeps_real_counters_and_drops_attestation_claims():
    projected = project_peer_metrics({**document(), "private_key": "never-copy", "peer_id": "local-secret"})
    assert projected["status"] == "observed"
    assert projected["peer_count"] == 1
    assert projected["peers"][0]["cryptographically_verified_receipts"] == 3
    assert projected["peers"][0]["latency_history"] == [{"elapsed_ms": 10, "receipt_latency_ms": 75}]
    assert projected["independent_host_provenance_verified"] is False
    assert projected["authenticated_or_attested"] is False
    assert projected["live_trading_authorized"] is False
    assert projected["evidence_class"] == "single_process_loopback_probe"
    assert "private_key" not in json.dumps(projected)
    assert "local-secret" not in json.dumps(projected)


def test_empty_peer_list_is_an_observation_not_a_failure():
    projected = project_peer_metrics(document(peers=[]))
    assert projected["status"] == "observed"
    assert projected["peer_count"] == 0
    assert projected["peers"] == []


@pytest.mark.parametrize("mutator, reason", [
    (lambda body: body.update(schema="other"), "invalid_peer_metrics_contract"),
    (lambda body: body.update(live_execution=True), "invalid_peer_metrics_contract"),
    (lambda body: body.update(independent_hosts_verified=True), "invalid_peer_metrics_contract"),
    (lambda body: body["peers"][0].update(extra=1), "invalid_peer_metrics_shape"),
    (lambda body: body["peers"][0].update(connected=1), "invalid_peer_metrics_shape"),
    (lambda body: body["peers"].append(dict(body["peers"][0])), "invalid_peer_metrics_identity"),
    (lambda body: body["peers"][0].update(peer_id="peer-a"), "invalid_peer_metrics_identity"),
    (lambda body: body["peers"][0].update(connections=True), "invalid_peer_metrics_counter"),
    (lambda body: body["peers"][0].update(disconnects=-1), "invalid_peer_metrics_counter"),
    (lambda body: body["peers"][0].update(latency_history=[{"elapsed_ms": 2, "receipt_latency_ms": 1}, {"elapsed_ms": 1, "receipt_latency_ms": 1}]), "invalid_peer_latency_sample"),
    (lambda body: body["peers"][0].update(cryptographically_verified_receipts=5), "peer_metrics_invariant_failed"),
    (lambda body: body["peers"][0].update(connected=True, connections=0, published_messages=0, cryptographically_verified_receipts=0, unconfirmed_timeouts=0), "peer_metrics_invariant_failed"),
])
def test_invalid_documents_fail_closed(mutator, reason):
    body = document()
    mutator(body)
    with pytest.raises(ValueError, match=reason):
        project_peer_metrics(body)


def test_unconfigured_probe_does_not_connect(monkeypatch):
    monkeypatch.delenv(p2p_local_peer_metrics.PORT_ENV, raising=False)
    with patch.object(p2p_local_peer_metrics, "HTTPConnection") as connection:
        result = read_local_peer_metrics()
        connection.assert_not_called()
    assert result["status"] == "unavailable"
    assert result["reason"] == "not_configured"
    assert result["peer_count"] is None
    assert result["peers"] is None


def test_probe_reads_only_loopback_peer_metrics_and_bounds_the_body():
    with patch.object(p2p_local_peer_metrics, "HTTPConnection") as connection:
        http = connection.return_value
        http.getresponse.return_value.status = 200
        http.getresponse.return_value.read.return_value = json.dumps(document()).encode()
        result = read_local_peer_metrics({"OSIRIS_P2P_LOCAL_HEALTH_PORT": "9090"})
        connection.assert_called_once_with("127.0.0.1", 9090, timeout=0.3)
        http.request.assert_called_once_with("GET", "/peer-metrics")
        http.getresponse.return_value.read.assert_called_once_with(262145)
        http.close.assert_called_once()
    assert result["peers"][0]["unconfirmed_timeouts"] == 1
    assert result["evidence_class"] == "single_process_loopback_probe"


def test_probe_failure_does_not_invent_zero_peers():
    with patch.object(p2p_local_peer_metrics, "HTTPConnection") as connection:
        connection.return_value.request.side_effect = OSError("secret-dial-detail")
        result = read_local_peer_metrics({"OSIRIS_P2P_LOCAL_HEALTH_PORT": "9090"})
    assert result == {
        "status": "unavailable",
        "reason": "peer_metrics_unreachable_or_invalid",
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
    assert "secret-dial-detail" not in json.dumps(result)


def test_network_status_leaves_metrics_null_when_unconfigured(monkeypatch):
    monkeypatch.delenv("OSIRIS_P2P_LOCAL_HEALTH_PORT", raising=False)
    network = admin_centre.network_status()
    assert network["peer_telemetry"] == "unavailable_in_quant_api_process"
    assert network["local_peer_metrics"]["status"] == "unavailable"
    assert network["local_peer_metrics"]["reason"] == "not_configured"
    assert network["local_peer_metrics"]["peer_count"] is None
    assert network["local_peer_metrics"]["peers"] is None


def test_network_status_uses_metrics_when_the_probe_validates(monkeypatch):
    from osiris_api import p2p_local_health

    monkeypatch.setenv("OSIRIS_P2P_LOCAL_HEALTH_PORT", "9090")
    with patch.object(p2p_local_peer_metrics, "HTTPConnection") as connection, \
            patch.object(p2p_local_health, "HTTPConnection") as health:
        health.return_value.request.side_effect = OSError("health-down")
        http = connection.return_value
        http.getresponse.return_value.status = 200
        http.getresponse.return_value.read.return_value = json.dumps(document()).encode()
        network = admin_centre.network_status()
    assert network["peer_telemetry"] == "local_node_peer_metrics"
    assert network["local_live_node"]["status"] == "unavailable"
    assert network["local_peer_metrics"]["peer_count"] == 1
    assert network["peer_health"]["peer_count"] is None
    assert network["live_trading_authorized"] is False


def test_snapshot_review_hashes_bytes_and_refuses_host_attestation():
    raw = json.dumps(document()).encode()
    review = review_snapshot_bytes(raw)
    assert review["schema"] == "osiris.peer-metrics-snapshot-review.v1"
    assert review["valid"] is True
    assert review["independent_host_provenance_verified"] is False
    assert review["evidence_class"] == "operator_supplied_file"
    assert review["live_trading_authorized"] is False
    assert review["peer_count"] == 1
    assert len(review["source_sha256"]) == 64
    assert "not independent-host acceptance" in review["limitations"][0]
    rejected = review_snapshot_bytes(b'{"schema":"nope"}')
    assert rejected["valid"] is False
    assert rejected["peer_count"] is None
    assert rejected["independent_host_provenance_verified"] is False


def test_cli_review_does_not_attest_a_host(tmp_path):
    path = tmp_path / "peer-metrics.json"
    path.write_bytes(json.dumps(document()).encode())
    script = Path(__file__).resolve().parents[3] / "scripts" / "validate_peer_metrics_snapshot.py"
    completed = subprocess.run(
        [sys.executable, str(script), str(path)],
        capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 0
    review = json.loads(completed.stdout)
    assert review["valid"] is True
    assert review["independent_host_provenance_verified"] is False
    assert review["evidence_class"] == "operator_supplied_file"
    path.write_text("[]", encoding="utf-8")
    failed = subprocess.run(
        [sys.executable, str(script), str(path)],
        capture_output=True, text=True, check=False,
    )
    assert failed.returncode == 1
    assert json.loads(failed.stdout)["peer_count"] is None
