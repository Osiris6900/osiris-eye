"""Multi-source SNTP consensus for clock sync (system 39).

The single-host ``clock.probe`` lets one lying or misconfigured server decide
the measured offset. This module probes several operator-configured hosts and
only reports an offset when a quorum of distinct sources agree within a
tolerance band around the median; disagreement or too few replies fails
closed (no measurement) instead of trusting the fastest answer.

Consensus is still unauthenticated SNTP: it raises the bar from one source to
a majority, it does not authenticate time, change the OS clock, prove an
independent host, or authorize live trading.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from statistics import median
from typing import Any

from .clock import probe as _probe

SCHEMA = "osiris.clock-consensus.v1"
MIN_SOURCES = 2
MAX_SOURCES = 8
DEFAULT_AGREEMENT_TOLERANCE_MS = 250.0
MAX_AGREEMENT_TOLERANCE_MS = 5_000.0
_MEASUREMENT_KEYS = frozenset({
    "offset_ms",
    "round_trip_ms",
    "stratum",
    "time_source_authenticated",
    "os_clock_changed",
})


def _finite(value: Any, low: float, high: float) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    if not low <= value <= high:
        return None
    return float(value)


def _valid_measurement(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping) or set(value) != _MEASUREMENT_KEYS:
        return None
    if value["time_source_authenticated"] is not False:
        return None
    if value["os_clock_changed"] is not False:
        return None
    offset = _finite(value["offset_ms"], -86_400_000.0, 86_400_000.0)
    round_trip = _finite(value["round_trip_ms"], 0.0, 5_000.0)
    stratum = value["stratum"]
    if offset is None or round_trip is None:
        return None
    if type(stratum) is not int or not 1 <= stratum <= 15:
        return None
    return {
        "offset_ms": offset,
        "round_trip_ms": round_trip,
        "stratum": stratum,
        "time_source_authenticated": False,
        "os_clock_changed": False,
    }


def assess_consensus(
    measurements: Sequence[Any],
    *,
    configured_sources: int | None = None,
    agreement_tolerance_ms: float = DEFAULT_AGREEMENT_TOLERANCE_MS,
) -> dict[str, Any]:
    """Return a consensus report; ``measurement`` is None when fail-closed.

    ``configured_sources`` is how many distinct hosts the operator configured;
    the quorum is a majority of that count, so silent hosts cannot lower the
    bar. It defaults to the number of measurements supplied.
    """
    tolerance = _finite(agreement_tolerance_ms, 1.0, MAX_AGREEMENT_TOLERANCE_MS)
    if tolerance is None:
        raise ValueError("invalid_clock_consensus_policy")
    if not isinstance(measurements, (list, tuple)) or len(measurements) > MAX_SOURCES:
        raise ValueError("invalid_clock_consensus_input")
    configured = len(measurements) if configured_sources is None else configured_sources
    if type(configured) is not int or not MIN_SOURCES <= configured <= MAX_SOURCES:
        raise ValueError("invalid_clock_consensus_policy")
    quorum = configured // 2 + 1
    valid = [item for item in (_valid_measurement(m) for m in measurements) if item]
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "configured_sources": configured,
        "responding_sources": len(valid),
        "quorum_required": quorum,
        "agreement_tolerance_ms": tolerance,
        "agreeing_sources": 0,
        "outlier_sources": 0,
        "admitted": False,
        "reasons": [],
        "measurement": None,
        "time_source_authenticated": False,
        "os_clock_changed": False,
        "independent_host_verified": False,
        "live_trading_authorized": False,
    }
    if len(valid) < quorum:
        report["reasons"] = ["clock_consensus_quorum_not_met"]
        return report
    centre = median(item["offset_ms"] for item in valid)
    inliers = [item for item in valid if abs(item["offset_ms"] - centre) <= tolerance]
    report["agreeing_sources"] = len(inliers)
    report["outlier_sources"] = len(valid) - len(inliers)
    if len(inliers) < quorum:
        report["reasons"] = ["clock_sources_disagree"]
        return report
    report["admitted"] = True
    report["measurement"] = {
        # Median of the agreeing sources only; worst stratum and slowest
        # round trip among them, so downstream gates see the weakest link.
        "offset_ms": median(item["offset_ms"] for item in inliers),
        "round_trip_ms": max(item["round_trip_ms"] for item in inliers),
        "stratum": max(item["stratum"] for item in inliers),
        "time_source_authenticated": False,
        "os_clock_changed": False,
    }
    return report


def probe_consensus(
    hosts: Sequence[str],
    *,
    prober: Callable[[str], dict] = _probe,
    agreement_tolerance_ms: float = DEFAULT_AGREEMENT_TOLERANCE_MS,
) -> dict[str, Any]:
    """Probe each distinct configured host once and assess consensus.

    A host that errors counts as silent; it never lowers the quorum.
    Duplicate hosts are rejected so one server cannot vote twice.
    """
    if not isinstance(hosts, (list, tuple)) or not MIN_SOURCES <= len(hosts) <= MAX_SOURCES:
        raise ValueError("invalid_clock_consensus_hosts")
    if any(not isinstance(host, str) or not host or host != host.strip() for host in hosts):
        raise ValueError("invalid_clock_consensus_hosts")
    if len(set(hosts)) != len(hosts):
        raise ValueError("duplicate_clock_consensus_host")
    measurements: list[Any] = []
    failures = 0
    for host in hosts:
        try:
            measurements.append(prober(host))
        except (OSError, ValueError):
            failures += 1
    report = assess_consensus(
        measurements,
        configured_sources=len(hosts),
        agreement_tolerance_ms=agreement_tolerance_ms,
    )
    report["failed_sources"] = failures
    return report
