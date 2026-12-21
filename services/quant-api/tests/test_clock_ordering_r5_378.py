"""#378 round-5 regressions: fail-closed gaps in drift/ordering.

Injected clocks only; nothing here is independent-host evidence and
live_trading_authorized stays False throughout.
"""

import json
import struct
from datetime import datetime, timedelta, timezone

import pytest

from osiris_api.control_plane import clock as clock_mod
from osiris_api.control_plane.clock import (
    assess_timestamp_provenance,
    current_clock_health,
    install_clock_health,
    measure_reply,
    ntp_stamp,
    read_host_clock_health,
)
from osiris_api.control_plane.clock_ordering import (
    ClockOrderGate,
    admit_mesh,
    assess_operator_samples,
    evaluate_sample,
)
from osiris_api.control_plane.database import Database, digest
from osiris_api.research_lab import clock as lab_clock

CONTENT = digest({"kind": "r5-378"})
NOW = 1_700_000_000


def sample(offset=10, *, at=NOW, rtt=20):
    return {
        "offset_ms": offset,
        "round_trip_ms": rtt,
        "stratum": 2,
        "time_source_authenticated": False,
        "os_clock_changed": False,
        "sampled_at": at,
    }


def gate(tmp_path, name="node", *, clock, peer_id="local", **policy):
    return ClockOrderGate(
        Database(str(tmp_path / f"{name}.db")), clock=clock, peer_id=peer_id, **policy
    )


def test_excessive_round_trip_is_a_fail_closed_decision_not_an_exception(tmp_path):
    decision = evaluate_sample(sample(rtt=9_000), now=NOW)
    assert decision["action"] == "fail_closed"
    assert decision["reasons"] == ["excessive_round_trip"]
    now = [NOW]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample())
    service.record_sample(sample(rtt=9_000))
    # The bad sample replaces the admitted one instead of leaving it live.
    with pytest.raises(ValueError, match="excessive_round_trip"):
        service.admit("origin-a", 1, "event-1", NOW * 1000, CONTENT)


def test_sample_age_counts_from_sampled_at_not_evaluated_at(tmp_path):
    now = [NOW + 59]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample(at=NOW))  # 59s old at record time: admitted
    now[0] = NOW + 61  # sample is 61s old though decision is 2s old
    with pytest.raises(ValueError, match="stale_clock_sample"):
        service.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)


def test_tightened_round_trip_policy_rejects_previously_admitted(tmp_path):
    wide = gate(tmp_path, "wide", clock=lambda: NOW, max_round_trip_ms=5_000)
    wide.record_sample(sample(rtt=4_000))
    tight = ClockOrderGate(wide.db, clock=lambda: NOW, max_round_trip_ms=100)
    with pytest.raises(ValueError, match="excessive_round_trip"):
        tight.require_within_drift()


def test_sampled_at_regression_is_refused_and_latest_kept(tmp_path):
    now = [NOW + 10]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample(at=NOW + 10))
    with pytest.raises(ValueError, match="clock_sample_regression"):
        service.record_sample(sample(offset=9_000, at=NOW + 5))
    assert service.latest()["admitted"] is True


def test_event_time_regression_per_origin_is_refused(tmp_path):
    now = [NOW]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample())
    service.admit("origin-a", 1, "event-1", NOW * 1000 + 500, CONTENT)
    with pytest.raises(ValueError, match="clock_event_time_regression"):
        service.admit("origin-a", 2, "event-2", NOW * 1000 + 499, CONTENT)
    assert [e["seq"] for e in service.events("origin-a")] == [1]


def test_rewound_cursor_cannot_readmit_a_duplicate_seq(tmp_path):
    now = [NOW]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample())
    service.admit("origin-a", 1, "event-1", NOW * 1000, CONTENT)
    service.admit("origin-a", 2, "event-2", NOW * 1000, CONTENT)
    with service.db.transaction() as conn:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection='clock-order-cursors'"
        ).fetchone()
        body = json.loads(row["body"])
        body.update(last_seq=1, last_event_id="event-1", last_event_ms=NOW * 1000)
        conn.execute(
            "UPDATE cp_documents SET body=? WHERE collection='clock-order-cursors'",
            (json.dumps(body),),
        )
    with pytest.raises(ValueError, match="clock_sequence_regression"):
        service.admit("origin-a", 2, "event-2b", NOW * 1000, CONTENT)


def test_cursor_pointing_at_missing_or_mismatched_event_is_corrupt(tmp_path):
    now = [NOW]
    service = gate(tmp_path, clock=lambda: now[0])
    service.record_sample(sample())
    service.admit("origin-a", 1, "event-1", NOW * 1000, CONTENT)
    with service.db.transaction() as conn:
        conn.execute(
            "UPDATE cp_documents SET body=? WHERE collection='clock-order-cursors'",
            (json.dumps({
                "origin": "origin-a", "last_seq": 1,
                "last_event_id": "event-1", "last_event_ms": NOW * 1000 + 1,
            }),),
        )
    with pytest.raises(ValueError, match="clock_cursor_corrupt"):
        service.admit("origin-a", 2, "event-2", NOW * 1000, CONTENT)


def test_operator_bundle_needs_two_non_loopback_hosts():
    def bundle(hosts):
        return {
            "evidence_level": "operator_supplied_samples",
            "now": NOW,
            "hosts": [{"host_id": h, **sample()} for h in hosts],
        }

    for hosts in (["host-a"], ["127.0.0.1", "host-b"], ["a.localhost", "host-b"],
                  ["host-a", "host-a"]):
        report = assess_operator_samples(bundle(hosts))
        assert report["mesh_admitted"] is False, hosts
        assert report["drift_check"] == "fail_closed"
        assert report["status"] == "BLOCKED"
        assert report["live_trading_authorized"] is False
    assert assess_operator_samples(bundle(["host-a", "host-b"]))["mesh_admitted"] is True


def test_mesh_requires_distinct_peers_and_names_partial_admission(tmp_path):
    a = gate(tmp_path, "a", clock=lambda: NOW, peer_id="node-a")
    b = gate(tmp_path, "b", clock=lambda: NOW, peer_id="node-a")
    a.record_sample(sample())
    b.record_sample(sample())
    with pytest.raises(ValueError, match="clock_mesh_peer_not_distinct"):
        admit_mesh([a, b], "origin-a", 1, "event-1", NOW * 1000, CONTENT)

    # Clock on the second gate jumps after preflight: first gate admits,
    # second refuses. That must be named partial, never "none admitted".
    calls = [0]

    def jumping():
        calls[0] += 1
        return NOW if calls[0] <= 2 else NOW + 3_600

    healthy = gate(tmp_path, "h", clock=lambda: NOW, peer_id="node-h")
    jumper = gate(tmp_path, "j", clock=jumping, peer_id="node-j")
    healthy.record_sample(sample())
    jumper.record_sample(sample())
    with pytest.raises(ValueError, match="clock_mesh_partial_admission"):
        admit_mesh([healthy, jumper], "origin-a", 1, "event-1", NOW * 1000, CONTENT)
    assert [e["seq"] for e in healthy.events("origin-a")] == [1]
    assert jumper.events("origin-a") == []


def _packet(fields=None):
    packet = bytearray(48)
    packet[0], packet[1] = 0x24, 1
    packet[16:24] = ntp_stamp(NOW)
    packet[24:32] = b"12345678"
    packet[32:40] = ntp_stamp(NOW + 0.010)
    packet[40:48] = ntp_stamp(NOW + 0.012)
    for offset, raw in (fields or {}).items():
        packet[offset:offset + len(raw)] = raw
    return bytes(packet)


def test_sntp_reply_rejects_zero_reference_and_huge_root_dispersion():
    ok = measure_reply(_packet(), b"12345678", NOW, NOW + 0.02, 0.02)
    assert ok["time_source_authenticated"] is False
    with pytest.raises(ValueError, match="untrusted_or_invalid_ntp_reply"):
        measure_reply(_packet({16: b"\x00" * 8}), b"12345678", NOW, NOW + 0.02, 0.02)
    with pytest.raises(ValueError, match="untrusted_or_invalid_ntp_reply"):
        measure_reply(
            _packet({8: struct.pack("!I", 2 * 65536)}),
            b"12345678", NOW, NOW + 0.02, 0.02,
        )


def test_provenance_offset_and_uncertainty_beyond_bound_are_untrusted():
    receive = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
    for kwargs, cause in (
        ({"clock_offset_ms": 9_000}, "clock_offset_exceeded"),
        ({"clock_uncertainty_ms": 9_000}, "clock_uncertainty_exceeded"),
    ):
        result = assess_timestamp_provenance(
            event_time=receive - timedelta(seconds=1),
            receive_time=receive,
            **kwargs,
        )
        assert result["trusted"] is False
        assert cause in result["causes"]
        assert result["live_trading_authorized"] is False


def test_injected_health_claim_is_checked_against_its_own_numbers():
    try:
        install_clock_health({
            "status": "healthy", "reason": "synchronized",
            "clock_source_id": "forged", "offset_ms": 99_999,
            "uncertainty_ms": 1.0, "orders_fail_closed": False,
            "live_trading_authorized": True, "network_probe": True,
        })
        health = current_clock_health()
        assert health["status"] == "degraded"
        assert health["orders_fail_closed"] is True
        assert health["live_trading_authorized"] is False
        install_clock_health({
            "status": "healthy", "reason": "synchronized",
            "clock_source_id": "labelled", "offset_ms": 0.0,
            "uncertainty_ms": None, "orders_fail_closed": False,
            "live_trading_authorized": False, "network_probe": False,
        })
        assert current_clock_health()["orders_fail_closed"] is True
    finally:
        install_clock_health(clock_mod.labelled_process_clock(
            source_id="osiris.test-health"))


def test_host_health_unknown_uncertainty_and_bad_stratum_fail_closed():
    def chrony_no_rms(argv):
        if argv[0] == "chronyc":
            return 0, ("System time : 0.000001 seconds fast of NTP time\n"
                       "Leap status : Normal\n")
        return 127, ""

    health = read_host_clock_health(runner=chrony_no_rms)
    assert health["status"] == "degraded"
    assert health["reason"] == "uncertainty_unknown"
    assert health["orders_fail_closed"] is True

    def ntp_unsynced(argv):
        if argv[0] in {"chronyc", "timedatectl"}:
            return 127, ""
        return 0, "leap_alarm, sync_ntp, stratum=16, offset=0.1, rootdisp=0.2"

    health = read_host_clock_health(runner=ntp_unsynced)
    assert health["orders_fail_closed"] is True


def test_research_lab_clock_bounds_and_sequence_gaps():
    assert lab_clock.evaluate(10, max_offset_ms=10**9)["orders_fail_closed"] is True
    assert lab_clock.skew_gate(
        "2026-12-19T00:00:00Z", "2026-12-19T01:00:00Z", max_skew_ms=10**9
    )["accepted"] is False
    gap = [
        {"event_time": "2026-12-19T00:00:00Z", "seq": 1},
        {"event_time": "2026-12-19T00:00:01Z", "seq": 3},
    ]
    assert lab_clock.sequence_check(gap)["reason"] == "seq_gap"
    negative = [dict(gap[0], seq=-1), dict(gap[1], seq=0)]
    assert lab_clock.sequence_check(negative)["ordered"] is False
    dup_id = [
        {"event_time": "2026-12-19T00:00:00Z", "seq": 1, "event_id": "e1"},
        {"event_time": "2026-12-19T00:00:01Z", "seq": 2, "event_id": "e1"},
    ]
    assert lab_clock.sequence_check(dup_id)["reason"] == "duplicate_event_id"
