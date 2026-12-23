"""Multi-source SNTP consensus fails closed on disagreement or silence."""
from __future__ import annotations

import pytest

from osiris_api.control_plane.clock_consensus import assess_consensus, probe_consensus
from osiris_api.control_plane.clock_ordering import sample_from_measurement


def _measurement(offset_ms, *, round_trip_ms=40.0, stratum=2):
    return {
        "offset_ms": offset_ms,
        "round_trip_ms": round_trip_ms,
        "stratum": stratum,
        "time_source_authenticated": False,
        "os_clock_changed": False,
    }


def test_agreeing_quorum_reports_median_and_weakest_link():
    report = assess_consensus([
        _measurement(10.0, round_trip_ms=30.0, stratum=1),
        _measurement(14.0, round_trip_ms=90.0, stratum=3),
        _measurement(12.0, round_trip_ms=50.0, stratum=2),
    ])
    assert report["admitted"] is True
    assert report["agreeing_sources"] == 3
    assert report["measurement"]["offset_ms"] == 12.0
    assert report["measurement"]["round_trip_ms"] == 90.0
    assert report["measurement"]["stratum"] == 3
    assert report["live_trading_authorized"] is False
    assert report["time_source_authenticated"] is False
    # The consensus measurement feeds the existing ordering gate unchanged.
    sample = sample_from_measurement(report["measurement"], 1_700_000_000)
    assert sample["offset_ms"] == 12.0


def test_one_lying_source_is_outvoted_not_averaged_in():
    report = assess_consensus([
        _measurement(10.0),
        _measurement(12.0),
        _measurement(11.0),
        _measurement(60_000.0),
    ])
    assert report["admitted"] is True
    assert report["outlier_sources"] == 1
    assert report["measurement"]["offset_ms"] == 11.0


def test_split_sources_fail_closed():
    report = assess_consensus([
        _measurement(0.0),
        _measurement(10.0),
        _measurement(60_000.0),
        _measurement(60_010.0),
    ])
    assert report["admitted"] is False
    assert report["measurement"] is None
    assert report["reasons"] == ["clock_sources_disagree"]


def test_silent_hosts_do_not_lower_the_quorum():
    report = probe_consensus(
        ["a.example", "b.example", "c.example"],
        prober=lambda host: _measurement(5.0) if host == "a.example" else (_ for _ in ()).throw(OSError("down")),
    )
    assert report["admitted"] is False
    assert report["failed_sources"] == 2
    assert report["quorum_required"] == 2
    assert report["reasons"] == ["clock_consensus_quorum_not_met"]


def test_duplicate_host_cannot_vote_twice():
    with pytest.raises(ValueError, match="duplicate_clock_consensus_host"):
        probe_consensus(["a.example", "a.example"], prober=lambda host: _measurement(0.0))


def test_authenticated_or_malformed_measurements_never_count():
    forged = _measurement(0.0)
    forged["time_source_authenticated"] = True
    report = assess_consensus([forged, _measurement(1.0), {"offset_ms": 2.0}])
    assert report["responding_sources"] == 1
    assert report["admitted"] is False
    assert report["measurement"] is None


def test_single_source_is_not_consensus():
    with pytest.raises(ValueError, match="invalid_clock_consensus_policy"):
        assess_consensus([_measurement(0.0)])
