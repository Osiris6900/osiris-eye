"""Local peer-metrics traces and gauges use summed counters, not peer ids."""
from __future__ import annotations

import json

import pytest

from osiris_api.control_plane.database import Database
from osiris_api.control_plane.observability import Observability
from osiris_api.control_plane.peer_telemetry import collect, observation_from_report

PEER = "12D3KooWAdminPeerMetricsExamp1e"


def document(**peer_overrides):
    peer = {
        "peer_id": PEER,
        "connected": True,
        "connections": 2,
        "disconnects": 1,
        "published_messages": 4,
        "cryptographically_verified_receipts": 3,
        "unconfirmed_timeouts": 1,
        "latency_history": [{"elapsed_ms": 10, "receipt_latency_ms": 75}],
    }
    peer.update(peer_overrides)
    return {
        "schema": "osiris.peer-metrics.v1",
        "scope": "local-node-process",
        "latency_kind": "verified_receipt_admission_ack",
        "independent_hosts_verified": False,
        "live_execution": False,
        "peers": [peer],
    }


def test_observation_sums_counters_and_omits_peer_ids():
    observation = observation_from_report(document())
    assert observation["peer_count"] == 1
    assert observation["cryptographically_verified_receipts"] == 3
    assert observation["unconfirmed_timeouts"] == 1
    assert observation["independent_host_provenance_verified"] is False
    assert observation["live_trading_authorized"] is False
    assert PEER not in json.dumps(observation)


def test_impossible_totals_are_rejected():
    with pytest.raises(ValueError, match="peer_metrics_invariant_failed"):
        observation_from_report(document(
            published_messages=1,
            cryptographically_verified_receipts=2,
            unconfirmed_timeouts=0,
        ))


def test_collect_stores_a_trace_and_prometheus_omits_peer_ids(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "control.sqlite3"))
    assert "osiris_p2p_" not in Observability(db).prometheus()
    raw = json.dumps(document()).encode()

    class Response:
        def read(self, limit):
            return raw[:limit]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Opener:
        def open(self, url, timeout=None):
            assert url == "http://127.0.0.1:9090/peer-metrics"
            return Response()

    monkeypatch.setattr(
        "osiris_api.control_plane.peer_telemetry.build_opener",
        lambda *_args, **_kwargs: Opener(),
    )
    stored = collect(db, "http://127.0.0.1:9090/peer-metrics")
    assert stored["trace_id"]
    assert stored["observation"]["published_messages"] == 4
    assert PEER not in json.dumps(stored["observation"])
    span = db.get("telemetry-outbox", stored["trace_id"])["value"]["payload"]
    assert span["name"] == "p2p.local_peer_metrics"
    assert {item["key"] for item in span["attributes"]} == {
        "peer_count", "connections", "disconnects", "published_messages",
        "cryptographically_verified_receipts", "unconfirmed_timeouts",
        "independent_host_provenance_verified", "evidence_class",
    }
    assert PEER not in json.dumps(span)
    text = Observability(db).prometheus()
    assert "osiris_p2p_verified_receipts 3" in text
    assert "osiris_p2p_unconfirmed_timeouts 1" in text
    assert "independent_host_provenance_verified=false" in text
    assert PEER not in text


def test_failed_collect_does_not_emit_zero_gauges(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "control.sqlite3"))

    class Opener:
        def open(self, url, timeout=None):
            raise OSError("secret-dial-detail")

    monkeypatch.setattr(
        "osiris_api.control_plane.peer_telemetry.build_opener",
        lambda *_args, **_kwargs: Opener(),
    )
    with pytest.raises(ValueError, match="local_peer_metrics_unavailable"):
        collect(db, "http://127.0.0.1:9090/peer-metrics")
    assert db.get("peer-telemetry", "latest") is None
    assert db.list("telemetry-outbox") == []
    assert "osiris_p2p_" not in Observability(db).prometheus()
    assert "secret-dial-detail" not in Observability(db).prometheus()


def test_host_attestation_is_not_recorded(tmp_path):
    db = Database(str(tmp_path / "control.sqlite3"))
    observation = observation_from_report(document())
    observation["independent_host_provenance_verified"] = True
    with pytest.raises(ValueError, match="invalid_peer_observation"):
        Observability(db).record_local_peer_observation(observation)
    assert db.list("telemetry-outbox") == []
