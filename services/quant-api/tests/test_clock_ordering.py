"""Process-local clock-drift gate and single-process ordering tests.

These tests inject clocks. They do not prove independent-host synchronization.
"""

import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from osiris_api.control_plane.clock import measure_reply, ntp_stamp, probe
from osiris_api.control_plane.clock_ordering import (
    DEFAULT_MAX_ABS_OFFSET_MS,
    ClockOrderGate,
    admit_mesh,
    assess_operator_samples,
    evaluate_sample,
    sample_from_measurement,
)
from osiris_api.control_plane.database import Database, digest

CONTENT = digest({"kind": "fixture"})


def sample(offset, *, at=1_700_000_000, rtt=20, stratum=2):
    return {
        "offset_ms": offset,
        "round_trip_ms": rtt,
        "stratum": stratum,
        "time_source_authenticated": False,
        "os_clock_changed": False,
        "sampled_at": at,
    }


def gate(tmp_path, name="node", *, clock, peer_id="local", **policy):
    return ClockOrderGate(
        Database(str(tmp_path / f"{name}.db")), clock=clock, peer_id=peer_id, **policy
    )


def test_within_drift_sample_admits_and_keeps_authentication_false():
    decision = evaluate_sample(sample(10), now=1_700_000_000, peer_id="local")
    assert decision["action"] == "admit"
    assert decision["admitted"] is True
    assert decision["reasons"] == []
    assert decision["time_source_authenticated"] is False
    assert decision["os_clock_changed"] is False
    assert decision["independent_host_verified"] is False
    assert decision["live_trading_authorized"] is False
    assert decision["decision_sha256"] == digest(
        {key: value for key, value in decision.items() if key != "decision_sha256"}
    )


def test_excessive_drift_fails_closed_without_raising():
    decision = evaluate_sample(sample(DEFAULT_MAX_ABS_OFFSET_MS + 1), now=1_700_000_000)
    assert decision["action"] == "fail_closed"
    assert decision["reasons"] == ["excessive_clock_drift"]
    boundary = evaluate_sample(sample(DEFAULT_MAX_ABS_OFFSET_MS), now=1_700_000_000)
    assert boundary["admitted"] is True
    negative = evaluate_sample(sample(-DEFAULT_MAX_ABS_OFFSET_MS - 1), now=1_700_000_000)
    assert negative["reasons"] == ["excessive_clock_drift"]


def test_future_and_stale_samples_are_ordered_after_excessive_drift():
    future = evaluate_sample(sample(10, at=1_700_000_100), now=1_700_000_000)
    assert future["reasons"] == ["clock_sample_from_future"]
    stale = evaluate_sample(sample(10, at=1_700_000_000), now=1_700_000_061)
    assert stale["reasons"] == ["stale_clock_sample"]
    fresh = evaluate_sample(sample(10, at=1_700_000_000), now=1_700_000_060)
    assert fresh["admitted"] is True
    both = evaluate_sample(sample(9_000, at=1_700_000_000), now=1_700_000_061)
    assert both["reasons"] == ["excessive_clock_drift", "stale_clock_sample"]


@pytest.mark.parametrize(
    "field, value, reason",
    [
        ("time_source_authenticated", True, "unverified_time_authentication_claim"),
        ("os_clock_changed", True, "os_clock_change_refused"),
        ("offset_ms", float("nan"), "invalid_clock_sample"),
        ("offset_ms", True, "invalid_clock_sample"),
        ("offset_ms", 10**20, "invalid_clock_sample"),
        ("stratum", 0, "invalid_clock_sample"),
        ("round_trip_ms", -1, "invalid_clock_sample"),
        ("sampled_at", -1, "invalid_clock_sample"),
    ],
)
def test_untrusted_or_unusable_samples_raise(field, value, reason):
    payload = sample(10)
    payload[field] = value
    with pytest.raises(ValueError, match=reason):
        evaluate_sample(payload, now=1_700_000_000)


def test_measurement_adapter_rejects_extra_claims():
    measurement = {
        "offset_ms": 1.5,
        "round_trip_ms": 4.0,
        "stratum": 1,
        "time_source_authenticated": False,
        "os_clock_changed": False,
    }
    adapted = sample_from_measurement(measurement, 1_700_000_000)
    assert evaluate_sample(adapted, now=1_700_000_000)["admitted"] is True
    with pytest.raises(ValueError, match="invalid_clock_sample"):
        sample_from_measurement({**measurement, "authenticated": True}, 1_700_000_000)


def test_controlled_measure_reply_is_what_the_gate_consumes():
    packet = bytearray(48)
    packet[0], packet[1] = 0x24, 1
    packet[24:32] = b"12345678"
    packet[16:24] = ntp_stamp(1_700_000_000)
    packet[32:40] = ntp_stamp(1_700_000_000.010)
    packet[40:48] = ntp_stamp(1_700_000_000.012)
    measured = measure_reply(bytes(packet), b"12345678", 1_700_000_000, 1_700_000_000.02, 0.02)
    decision = evaluate_sample(
        sample_from_measurement(measured, 1_700_000_000.02), now=1_700_000_000.02
    )
    assert decision["admitted"] is True
    assert decision["time_source_authenticated"] is False
    assert abs(decision["offset_ms"]) < DEFAULT_MAX_ABS_OFFSET_MS


def test_loopback_sntp_probe_stays_unauthenticated(tmp_path):
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(3)
    port = server.getsockname()[1]

    def reply():
        try:
            request, address = server.recvfrom(48)
            packet = bytearray(48)
            packet[0], packet[1] = 0x24, 1
            packet[24:32] = request[40:48]
            packet[16:24] = ntp_stamp(time.time())
            packet[32:40] = ntp_stamp(time.time())
            packet[40:48] = ntp_stamp(time.time())
            server.sendto(packet, address)
        finally:
            server.close()

    thread = threading.Thread(target=reply)
    thread.start()
    measured = probe("127.0.0.1", port)
    thread.join(timeout=3)
    now = time.time()
    service = gate(tmp_path, clock=lambda: now)
    decision = service.record_sample(sample_from_measurement(measured, now))
    assert decision["time_source_authenticated"] is False
    assert decision["independent_host_verified"] is False
    assert decision["admitted"] is (abs(measured["offset_ms"]) <= DEFAULT_MAX_ABS_OFFSET_MS)


def test_gate_refuses_events_until_a_fresh_within_drift_sample_exists(tmp_path):
    now = [1_700_000_000]
    service = gate(tmp_path, clock=lambda: now[0])
    with pytest.raises(ValueError, match="clock_drift_not_measured"):
        service.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)
    assert service.events("origin-a") == []
    refused = service.record_sample(sample(5_000, at=now[0]))
    assert refused["action"] == "fail_closed"
    with pytest.raises(ValueError, match="excessive_clock_drift"):
        service.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)
    assert service.events("origin-a") == []
    service.record_sample(sample(12, at=now[0]))
    admitted = service.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)
    assert admitted["seq"] == 1
    assert admitted["live_trading_authorized"] is False
    assert admitted["evidence_level"] == "single_process_monotonic_admission"
    assert service.events("origin-a") == [admitted]


def test_sequence_skew_and_replay_do_not_advance_the_cursor(tmp_path):
    now = [1_700_000_000]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample(1, at=now[0]))
    service.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)
    with pytest.raises(ValueError, match="clock_sequence_regression"):
        service.admit("origin-a", 1, "event-2", now[0] * 1000, CONTENT)
    with pytest.raises(ValueError, match="clock_sequence_gap"):
        service.admit("origin-a", 3, "event-3", now[0] * 1000, CONTENT)
    with pytest.raises(ValueError, match="event_timestamp_skew"):
        service.admit("origin-a", 2, "event-2", now[0] * 1000 + 1_001, CONTENT)
    boundary = service.admit("origin-a", 2, "event-2", now[0] * 1000 + 1_000, CONTENT)
    assert boundary["seq"] == 2
    with pytest.raises(ValueError, match="clock_event_id_conflict"):
        service.admit("origin-b", 1, "event-2", now[0] * 1000, CONTENT)
    assert [item["seq"] for item in service.events("origin-a")] == [1, 2]
    assert service.events("origin-b") == []


def test_stale_decision_and_clock_rollback_fail_closed(tmp_path):
    now = [1_700_000_000]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample(1, at=now[0]))
    now[0] = 1_700_000_060
    service.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)
    now[0] = 1_700_000_061
    with pytest.raises(ValueError, match="stale_clock_sample"):
        service.admit("origin-a", 2, "event-2", now[0] * 1000, CONTENT)
    now[0] = 1_700_000_100
    service.record_sample(sample(1, at=now[0]))
    now[0] = 1_700_000_090
    with pytest.raises(ValueError, match="authority_clock_rollback"):
        service.record_sample(sample(1, at=now[0]))
    assert service.latest()["evaluated_at"] == 1_700_000_100
    with pytest.raises(ValueError, match="clock_decision_ahead_of_authority"):
        service.require_within_drift()


def test_tightened_policy_rejects_a_previously_admitted_offset(tmp_path):
    now = [1_700_000_000]
    wide = gate(tmp_path, "wide", clock=lambda: now[0], max_abs_offset_ms=1_000)
    wide.record_sample(sample(800, at=now[0]))
    assert wide.require_within_drift()["admitted"] is True
    tight = ClockOrderGate(wide.db, clock=lambda: now[0], max_abs_offset_ms=250)
    with pytest.raises(ValueError, match="excessive_clock_drift"):
        tight.require_within_drift()


def test_tampered_decision_is_not_admitted(tmp_path):
    now = [1_700_000_000]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample(1, at=now[0]))
    with service.db.transaction() as conn:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection='clock-drift-latest'"
        ).fetchone()
        body = json.loads(row["body"])
        body["offset_ms"] = 0
        conn.execute(
            "UPDATE cp_documents SET body=? WHERE collection='clock-drift-latest'",
            (json.dumps(body),),
        )
    with pytest.raises(ValueError, match="clock_decision_digest_mismatch"):
        service.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)
    assert service.events("origin-a") == []


def test_history_keeps_the_fail_closed_sample_after_recovery(tmp_path):
    now = [1_700_000_000]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample(9_000, at=now[0]))
    service.record_sample(sample(4, at=now[0]))
    with service.db.transaction() as conn:
        rows = conn.execute(
            "SELECT id FROM cp_documents WHERE collection='clock-drift-decisions' ORDER BY id"
        ).fetchall()
    assert [row["id"] for row in rows] == [
        "sample-00000000000000000001",
        "sample-00000000000000000002",
    ]
    assert service.latest()["record_id"] == "sample-00000000000000000002"
    assert service.latest()["admitted"] is True


def test_single_process_mesh_admits_all_or_none(tmp_path):
    now = [1_700_000_000]
    healthy = gate(tmp_path, "healthy", clock=lambda: now[0], peer_id="node-a")
    drifted = gate(tmp_path, "drifted", clock=lambda: now[0], peer_id="node-b")
    healthy.record_sample(sample(5, at=now[0]))
    drifted.record_sample(sample(4_000, at=now[0]))
    with pytest.raises(ValueError, match="excessive_clock_drift"):
        admit_mesh(
            [healthy, drifted], "origin-a", 1, "event-1", now[0] * 1000, CONTENT
        )
    assert healthy.events("origin-a") == []
    assert drifted.events("origin-a") == []
    drifted.record_sample(sample(8, at=now[0]))
    admitted = admit_mesh(
        [healthy, drifted], "origin-a", 1, "event-1", now[0] * 1000, CONTENT
    )
    assert [item["peer_id"] for item in admitted] == ["node-a", "node-b"]
    assert admitted[0]["content_sha256"] == admitted[1]["content_sha256"] == CONTENT
    with pytest.raises(ValueError, match="clock_mesh_database_not_isolated"):
        admit_mesh([healthy, healthy], "origin-a", 2, "event-2", now[0] * 1000, CONTENT)


def test_operator_bundle_cannot_declare_itself_verified():
    bundle = {
        "evidence_level": "operator_supplied_samples",
        "now": 1_700_000_000,
        "hosts": [
            {"host_id": "host-a", **sample(10)},
            {"host_id": "host-b", **sample(20)},
        ],
        "independent_host_verified": False,
        "release_gate_accepted": False,
        "live_trading_authorized": False,
    }
    report = assess_operator_samples(bundle)
    assert report["status"] == "BLOCKED"
    assert report["drift_check"] == "within_bound"
    assert report["mesh_admitted"] is True
    assert report["independent_host_verified"] is False
    assert report["release_gate_accepted"] is False
    assert report["unblock"]
    drifted = {
        "evidence_level": "operator_supplied_samples",
        "now": 1_700_000_000,
        "hosts": [{"host_id": "host-a", **sample(9_000)}],
    }
    refused = assess_operator_samples(drifted)
    assert refused["drift_check"] == "fail_closed"
    assert refused["mesh_admitted"] is False
    local = {
        "evidence_level": "operator_supplied_samples",
        "now": 1_700_000_000,
        "hosts": [{"host_id": "127.0.0.1", **sample(1)}],
    }
    assert assess_operator_samples(local)["loopback_or_local_hosts"] is True
    claimed = {**bundle, "independent_host_verified": True}
    with pytest.raises(ValueError, match="fabricated_independent_host_claim"):
        assess_operator_samples(claimed)


def test_rejected_sample_does_not_replace_a_recorded_decision(tmp_path):
    now = [1_700_000_000]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample(1, at=now[0]))
    rejected = sample(1, at=now[0])
    rejected["os_clock_changed"] = True
    with pytest.raises(ValueError, match="os_clock_change_refused"):
        service.record_sample(rejected)
    assert service.latest()["admitted"] is True
    assert service.latest()["record_id"] == "sample-00000000000000000001"


def test_self_check_script_stays_blocked_and_fails_closed_on_excess(tmp_path):
    script = Path(__file__).resolve().parents[3] / "scripts" / "clock_drift_ordering_check.py"
    report_path = tmp_path / "self-check.json"
    completed = subprocess.run(
        [sys.executable, str(script), "--output", str(report_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(report_path.read_text())
    assert report["self_check_passed"] is True
    assert report["status"] == "BLOCKED"
    assert report["independent_host_verified"] is False
    assert report["release_gate_accepted"] is False
    assert report["evidence_level"] == "single_host_injected_clock"
    assert report["excessive_reasons"] == ["excessive_clock_drift"]

    samples = tmp_path / "samples.json"
    samples.write_text(json.dumps({
        "evidence_level": "operator_supplied_samples",
        "now": 1_700_000_000,
        "hosts": [{"host_id": "host-a", **sample(9_000)}],
    }))
    scored = tmp_path / "scored.json"
    failed = subprocess.run(
        [sys.executable, str(script), "--samples", str(samples), "--output", str(scored)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert failed.returncode == 1
    body = json.loads(scored.read_text())
    assert body["drift_check"] == "fail_closed"
    assert body["status"] == "BLOCKED"
    claimed = tmp_path / "claimed.json"
    claimed.write_text(json.dumps({
        "evidence_level": "operator_supplied_samples",
        "now": 1_700_000_000,
        "independent_host_verified": True,
        "hosts": [{"host_id": "host-a", **sample(1)}],
    }))
    rejected = subprocess.run(
        [sys.executable, str(script), "--samples", str(claimed)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rejected.returncode == 1
    assert "fabricated_independent_host_claim" in rejected.stderr


def test_invalid_policy_and_mesh_shape_fail_closed(tmp_path):
    with pytest.raises(ValueError, match="invalid_clock_policy"):
        ClockOrderGate(Database(str(tmp_path / "bad.db")), max_abs_offset_ms=0)
    with pytest.raises(ValueError, match="invalid_clock_mesh"):
        admit_mesh([], "origin-a", 1, "event-1", 0, CONTENT)
    service = gate(tmp_path, clock=lambda: 1_700_000_000)
    service.record_sample(sample(1))
    with pytest.raises(ValueError, match="invalid_sequence"):
        service.admit("origin-a", True, "event-1", 1_700_000_000_000, CONTENT)
    with pytest.raises(ValueError, match="invalid_content_digest"):
        service.admit("origin-a", 1, "event-1", 1_700_000_000_000, "A" * 64)
