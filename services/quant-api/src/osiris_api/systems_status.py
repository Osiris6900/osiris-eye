"""Per-system dashboard status for the 70-system platform view (slice C).

The registry (``module_registry.MODULES``) currently carries more than
the 70 systems the dashboard is asked to cover; every registered system
is reported (never truncated to an arbitrary 70) and ``coverage_met``
states whether the registry reaches the expected 70.

Health and last-run are earned, never fabricated: a system reports
``health="unknown"`` and ``last_run=None`` until code in this process
actually runs it and calls :func:`record_run`.  Nothing here enables
execution: paper-only, ``live_trading_authorized`` is always False.

Gap-fill primitives for system 63 (venue intelligence), system 64
(capacity) and system 61 (safe model deployment) live here too.  Venue
intelligence was missing; capacity and the model rollout gate existed
only behind the shared API token, so RBAC-gated wrappers (see
``systems_status_routes``) reuse those primitives and add fail-closed
checks instead of duplicating their math.
"""
from __future__ import annotations

import math
import threading
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from .module_registry import MODULES
from .phase9_systems import estimate_portfolio_capacity
from .phase11_systems import evaluate_model_rollout

EXPECTED_SYSTEMS = 70
HEALTH_VALUES = ("healthy", "degraded", "unavailable", "unknown")

# Primitive -> registry system whose run record it updates.  The three
# primitives are views onto these registered systems, not new registry
# entries, so the module count other dashboards rely on is unchanged.
PRIMITIVE_SYSTEM_IDS = {
    "venue_intelligence": "execution_intelligence",      # system 63
    "capacity": "portfolio_capacity_crowding",           # system 64
    "model_deployment": "model_deployment_rollback",     # system 61
}

_lock = threading.Lock()
_runs: dict[str, dict[str, Any]] = {}
_KNOWN_IDS = {module["id"] for module in MODULES}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def record_run(system_id: str, health: str, *, at: datetime | None = None,
               detail: str = "") -> dict[str, Any]:
    """Record that ``system_id`` actually ran in this process.

    Unknown ids and health values are rejected so a typo can never
    create a phantom healthy system on the dashboard.
    """
    if system_id not in _KNOWN_IDS:
        raise ValueError(f"unknown system id: {system_id}")
    if health not in HEALTH_VALUES or health == "unknown":
        raise ValueError(f"health must be one of {HEALTH_VALUES[:-1]}")
    when = at or _utc_now()
    if when.tzinfo is None:
        raise ValueError("run timestamp must be timezone-aware")
    entry = {"health": health, "last_run": when.astimezone(timezone.utc).isoformat(),
             "detail": str(detail)[:200]}
    with _lock:
        _runs[system_id] = entry
    return dict(entry)


def clear_runs() -> None:
    """Test/reset hook: forget in-process run records."""
    with _lock:
        _runs.clear()


def systems_status(*, at: datetime | None = None) -> dict[str, Any]:
    """Status, health and last run for every registered system."""
    when = at or _utc_now()
    if when.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    with _lock:
        runs = {key: dict(value) for key, value in _runs.items()}
    systems = []
    for module in MODULES:
        run = runs.get(module["id"])
        systems.append({
            "id": module["id"],
            "name": module["name"],
            "status": module["status"],
            "health": run["health"] if run else "unknown",
            "last_run": run["last_run"] if run else None,
            "health_detail": run["detail"] if run else
                "no run recorded in this process",
            "capabilities": list(module.get("capabilities", [])),
            "endpoint": module.get("endpoint"),
        })
    return {
        "schema": "osiris.systems_status.v1",
        "generated_at": when.astimezone(timezone.utc).isoformat(),
        "expected_systems": EXPECTED_SYSTEMS,
        "total_systems": len(systems),
        "coverage_met": len(systems) >= EXPECTED_SYSTEMS,
        "by_status": dict(sorted(Counter(s["status"] for s in systems).items())),
        "by_health": {value: sum(1 for s in systems if s["health"] == value)
                      for value in HEALTH_VALUES},
        "systems": systems,
        "health_source": "in_process_run_registry",
        "mode": "paper_only",
        "execution_enabled": False,
        "live_trading_authorized": False,
    }


def _number(value: Any, name: str, *, minimum: float | None = None,
            maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    value = float(value)
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


def evaluate_venue_intelligence(venues: Any, *,
                                max_quote_age_seconds: float = 60.0) -> dict[str, Any]:
    """System 63: rank caller-supplied venue snapshots, fail closed.

    A venue is eligible only with fresh quotes and displayed depth.
    Ranking is a transparent cost heuristic (spread + fee + latency
    penalty); it is not a routing decision and no venue is contacted.
    """
    max_age = _number(max_quote_age_seconds, "max_quote_age_seconds", minimum=0)
    if not isinstance(venues, list) or not venues:
        raise ValueError("venues must be a non-empty list")
    if len(venues) > 100:
        raise ValueError("at most 100 venues per evaluation")
    rows, seen = [], set()
    for row in venues:
        if not isinstance(row, dict):
            raise ValueError("each venue must be an object")
        venue = row.get("venue")
        if not isinstance(venue, str) or not venue.strip() or len(venue) > 64:
            raise ValueError("venue name is required (max 64 chars)")
        if venue in seen:
            raise ValueError(f"duplicate venue: {venue}")
        seen.add(venue)
        spread = _number(row.get("spread_bps"), "spread_bps", minimum=0)
        fee = _number(row.get("fee_bps", 0), "fee_bps", minimum=0)
        latency = _number(row.get("latency_ms"), "latency_ms", minimum=0)
        depth = _number(row.get("depth_quantity"), "depth_quantity", minimum=0)
        age = _number(row.get("quote_age_seconds"), "quote_age_seconds", minimum=0)
        uptime = _number(row.get("uptime_ratio", 1), "uptime_ratio",
                         minimum=0, maximum=1)
        reasons = []
        if age > max_age:
            reasons.append("stale_quote")
        if depth <= 0:
            reasons.append("no_displayed_depth")
        if uptime < 0.9:
            reasons.append("low_uptime")
        cost = spread + fee + latency / 100.0
        rows.append({"venue": venue, "eligible": not reasons,
                     "ineligibility_reasons": reasons,
                     "estimated_cost_bps": cost, "spread_bps": spread,
                     "fee_bps": fee, "latency_ms": latency,
                     "depth_quantity": depth, "quote_age_seconds": age,
                     "uptime_ratio": uptime})
    eligible = sorted((r for r in rows if r["eligible"]),
                      key=lambda r: (r["estimated_cost_bps"], r["venue"]))
    return {
        "system": 63, "primitive": "venue_intelligence",
        "venues": rows,
        "ranked_eligible_venues": [r["venue"] for r in eligible],
        "best_venue": eligible[0]["venue"] if eligible else None,
        "source": "caller_supplied_snapshots",
        "venue_contacted": False, "routing_authorized": False,
        "mode": "paper_only", "execution_enabled": False,
        "live_trading_authorized": False,
    }


def evaluate_capacity(positions: Any, participation_rate: float = 0.10,
                      stress_volume_haircut: float = 0.50,
                      crowding_exit_days: float = 5.0) -> dict[str, Any]:
    """System 64: capacity/crowding view over the phase-9 primitive."""
    threshold = _number(crowding_exit_days, "crowding_exit_days", minimum=0)
    if threshold <= 0:
        raise ValueError("crowding_exit_days must be positive")
    result = estimate_portfolio_capacity(
        positions, participation_rate, stress_volume_haircut)
    crowded = []
    for row in result["positions"]:
        stressed = row["stressed_exit_days"]
        row["crowding_flag"] = stressed is None or stressed > threshold
        if row["crowding_flag"]:
            crowded.append(row["asset"])
    return {
        "system": 64, "primitive": "capacity", **result,
        "crowding_exit_days_threshold": threshold,
        "crowded_assets": crowded,
        "capacity_gate": "review_required" if crowded else "within_threshold",
        "mode": "paper_only", "execution_enabled": False,
        "live_trading_authorized": False,
    }


def evaluate_safe_model_deployment(metrics: Any) -> dict[str, Any]:
    """System 61: safe model deployment gate, fail closed.

    Extends the phase-11 rollout gate with a mandatory rollback plan
    and a bounded canary fraction.  Even a fully green gate only makes
    the model canary-eligible on paper; production deployment is never
    authorized by this primitive.
    """
    if not isinstance(metrics, dict):
        raise ValueError("metrics must be an object")
    result = evaluate_model_rollout(metrics)
    failed = list(result["failed_gates"])
    if metrics.get("rollback_plan_present") is not True:
        failed.append("rollback_plan_present")
    canary = metrics.get("canary_fraction")
    if canary is None:
        failed.append("canary_fraction")
    else:
        canary = _number(canary, "canary_fraction", minimum=0, maximum=1)
        if canary <= 0 or canary > 0.10:
            failed.append("canary_fraction_within_10pct")
    return {
        "system": 61, "primitive": "safe_model_deployment",
        "status": "canary_eligible" if not failed else "blocked",
        "failed_gates": failed,
        "automatic_rollback_recommended": bool(failed),
        "canary_fraction": canary,
        "production_deployment_authorized": False,
        "mode": "paper_only", "execution_enabled": False,
        "live_trading_authorized": False,
    }
