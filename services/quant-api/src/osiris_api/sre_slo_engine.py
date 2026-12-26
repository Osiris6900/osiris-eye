"""System 51 deepening: SLO / error-budget / burn-rate engine.

Existing observability code records metrics and projects a coarse
health status; it never computes whether a service-level objective is
being met. This engine evaluates caller-supplied event windows against
an SLO target: availability, error rate, burn rate (observed error
rate divided by the allowed error rate), error-budget consumed /
remaining, and multi-window burn alert severity (fast/slow burn
thresholds 14.4 / 6 / 3 / 1). It also reports nearest-rank latency
percentiles and MTTR/MTBF from caller-supplied incident durations.

Fail-closed honesty: a window with zero events is ``unknown``, never
healthy; ``slo_met`` is judged on the longest window only and is
``None`` when that window has no data. Nothing here is production SLO
evidence and nobody is paged. Paper-only.
"""
from __future__ import annotations

import math
from typing import Any

from ._systems_f_common import PAPER_ONLY, integer, name, strict
from ._systems_f_common import finite as _finite_raw
from ._systems_f_common import series as _series_raw

SYSTEM_ID = 51
_MAX_DURATION_HOURS = 5 * 366 * 24.0
_MAX_EVENTS = 10 ** 15


def finite(value, field):
    try:
        return _finite_raw(value, field)
    except OverflowError:  # huge int is invalid input, never a crash
        raise ValueError(f"{field} must be a finite number") from None


def series(value, field):
    try:
        return _series_raw(value, field)
    except OverflowError:
        raise ValueError(f"{field} must contain finite numbers") from None


def _scaled_mean(values):
    """Mean that cannot overflow: sum([1e308, 1e308]) is inf even though
    the mean itself is representable."""
    try:
        return math.fsum(values) / len(values)
    except OverflowError:
        scale = max(abs(v) for v in values)
        return scale * (math.fsum(v / scale for v in values) / len(values))


def _wilson_ci95(good, total):
    """Wilson score interval for availability: a 10/10 window does not
    prove 100% availability, and the interval says so."""
    z = 1.96
    p = good / total
    denom = 1.0 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total
                         + z * z / (4 * total * total)) / denom
    return [max(0.0, centre - half), min(1.0, centre + half)]


def _percentile(sorted_values: list[float], pct: float) -> float:
    rank = max(1, math.ceil(pct / 100.0 * len(sorted_values)))
    return sorted_values[rank - 1]


def _alert_level(max_burn: float | None) -> str:
    if max_burn is None:
        return "unknown"
    # Relative epsilon so a mathematically exact burn of 1.0 (990/1000
    # against a 0.99 target) is not lost to binary float representation.
    eps = 1e-9
    if max_burn >= 14.4 * (1 - eps):
        return "page_fast_burn"
    if max_burn >= 6.0 * (1 - eps):
        return "page_slow_burn"
    if max_burn >= 3.0 * (1 - eps):
        return "ticket_elevated_burn"
    if max_burn >= 1.0 * (1 - eps):
        return "ticket_budget_burning"
    return "within_budget"


def evaluate_sre_slo(payload: dict[str, Any]) -> dict[str, Any]:
    strict(payload, {"slo_target", "windows"},
           {"latency_ms_samples", "incident_durations_minutes",
            "observation_hours"})
    target = finite(payload["slo_target"], "slo_target")
    if not 0.0 < target < 1.0:
        raise ValueError("slo_target must be in (0, 1), e.g. 0.99")
    allowed_error_rate = 1.0 - target
    raw_windows = payload["windows"]
    if not isinstance(raw_windows, list) or not 1 <= len(raw_windows) <= 32:
        raise ValueError("windows must be a list of 1..32 windows")

    seen: set[str] = set()
    windows: list[dict[str, Any]] = []
    for i, raw in enumerate(raw_windows):
        strict(raw, {"name", "duration_hours", "good_events",
                     "total_events"})
        window_name = name(raw["name"], f"windows[{i}].name")
        if window_name.casefold() in seen:
            raise ValueError(f"duplicate window name {window_name!r}")
        seen.add(window_name.casefold())
        duration = finite(raw["duration_hours"],
                          f"windows[{i}].duration_hours")
        if duration <= 0 or duration > _MAX_DURATION_HOURS:
            raise ValueError(
                f"windows[{i}].duration_hours must be in "
                f"(0, {_MAX_DURATION_HOURS:g}]")
        good = integer(raw["good_events"], f"windows[{i}].good_events",
                       minimum=0, maximum=_MAX_EVENTS)
        total = integer(raw["total_events"], f"windows[{i}].total_events",
                        minimum=0, maximum=_MAX_EVENTS)
        if good > total:
            raise ValueError(f"windows[{i}].good_events exceeds total_events")
        if total == 0:
            windows.append({
                "name": window_name, "duration_hours": duration,
                "good_events": good, "total_events": total,
                "state": "unknown", "availability": None,
                "availability_ci95": None, "sample_adequacy": "no_data",
                "error_rate": None, "burn_rate": None,
                "error_budget_consumed_fraction": None,
                "error_budget_remaining_fraction": None,
                "allowed_bad_events": None, "remaining_bad_events": None,
            })
            continue
        bad = total - good
        error_rate = bad / total
        burn = error_rate / allowed_error_rate
        windows.append({
            "name": window_name, "duration_hours": duration,
            "good_events": good, "total_events": total,
            "state": "measured", "availability": good / total,
            "availability_ci95": _wilson_ci95(good, total),
            # A burn rate from a handful of events is noise, not a page:
            # label it instead of letting it look like the 30d window.
            "sample_adequacy": "low_sample" if total < 100 else "adequate",
            "error_rate": error_rate, "burn_rate": burn,
            # Consumed == burn for a single window: bad events over the
            # bad events the budget allows in that window.
            "error_budget_consumed_fraction": burn,
            "error_budget_remaining_fraction": 1.0 - burn,
            "allowed_bad_events": allowed_error_rate * total,
            "remaining_bad_events": allowed_error_rate * total - bad,
        })

    burns = [w["burn_rate"] for w in windows if w["burn_rate"] is not None]
    max_burn = max(burns) if burns else None
    longest_hours = max(w["duration_hours"] for w in windows)
    longest_windows = [w for w in windows
                       if w["duration_hours"] == longest_hours]
    longest = longest_windows[0]
    # Tie at the longest duration: the verdict must not depend on list
    # order. Any unknown longest window makes the verdict unknown, and
    # every longest window must meet the target for slo_met.
    if any(w["availability"] is None for w in longest_windows):
        slo_met = None
    else:
        slo_met = all(w["availability"] >= target
                      for w in longest_windows)
    any_unknown = any(w["state"] == "unknown" for w in windows)
    if slo_met is None:
        verdict = "unknown_no_data_in_longest_window"
    elif not slo_met:
        verdict = "slo_breached_in_longest_window"
    elif any_unknown:
        verdict = "slo_met_but_some_windows_unknown"
    else:
        verdict = "slo_met_on_supplied_windows"

    latency = None
    if payload.get("latency_ms_samples") is not None:
        samples = series(payload["latency_ms_samples"],
                         "latency_ms_samples")
        if any(v < 0 for v in samples):
            raise ValueError("latency_ms_samples must be >= 0")
        ordered = sorted(samples)
        latency = {
            "count": len(ordered), "mean_ms": _scaled_mean(ordered),
            "p50_ms": _percentile(ordered, 50),
            "p95_ms": _percentile(ordered, 95),
            "p99_ms": _percentile(ordered, 99),
            "max_ms": ordered[-1],
            "percentile_method": "nearest_rank",
        }

    reliability = None
    if payload.get("incident_durations_minutes") is not None:
        durations = series(payload["incident_durations_minutes"],
                           "incident_durations_minutes")
        if any(v < 0 for v in durations):
            raise ValueError("incident_durations_minutes must be >= 0")
        try:
            total_downtime = math.fsum(durations)
        except OverflowError:
            raise ValueError(
                "incident_durations_minutes total is not finite") from None
        if not math.isfinite(total_downtime):
            raise ValueError("incident_durations_minutes total is not finite")
        reliability = {"incident_count": len(durations),
                       "mttr_minutes": _scaled_mean(durations),
                       "total_downtime_minutes": total_downtime,
                       "mtbf_hours": None}
        if payload.get("observation_hours") is not None:
            observation = finite(payload["observation_hours"],
                                 "observation_hours")
            if observation <= 0 or observation > _MAX_DURATION_HOURS:
                raise ValueError(
                    f"observation_hours must be in (0, {_MAX_DURATION_HOURS:g}]")
            reliability["mtbf_hours"] = observation / len(durations)
    elif payload.get("observation_hours") is not None:
        raise ValueError("observation_hours needs incident_durations_minutes")

    return {
        "system": SYSTEM_ID,
        "primitive": "slo_error_budget_burn_rate",
        "slo_target": target,
        "allowed_error_rate": allowed_error_rate,
        "windows": windows,
        "max_burn_rate": max_burn,
        "alert_level": _alert_level(max_burn),
        "longest_window": longest["name"],
        "longest_window_names": [w["name"] for w in longest_windows],
        "slo_met": slo_met,
        "verdict": verdict,
        "latency": latency,
        "reliability": reliability,
        "paged": False,
        "production_slo_evidence": False,
        "evidence_class": "caller_supplied_snapshot",
        **PAPER_ONLY,
    }
