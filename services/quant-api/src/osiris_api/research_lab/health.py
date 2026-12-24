"""#413 Production observability slice — health rollup and SLO burn rate.

Deterministic evaluation over caller-supplied observations (no metrics
backend is contacted).  The governing rule, shared with #412's dashboard
requirement: *unknown is not healthy*.  A check that is missing, stale,
or reporting an unrecognised status makes the rollup explicitly
``unknown``/``unhealthy`` — never silently green.  SLO burn rate turns
good/total event counts into an alert verdict against a target.
"""
import math
from typing import Dict

_STATUSES = ("ok", "degraded", "down", "unknown")
MAX_CHECKS = 10_000


def _finite(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # huge int is invalid input, never a crash
        return False


def evaluate_health(checks) -> Dict:
    """Roll up component checks: [{name, status, age_seconds, max_age}].

    Overall is ``healthy`` only when every check is present, fresh and
    ``ok``; any ``down``/stale/malformed check is ``unhealthy``; degraded
    or unknown (with nothing worse) is ``degraded``/``unknown``.
    """
    def result(overall, detail):
        return {"overall": overall, "healthy": overall == "healthy",
                "checks": detail, "live_execution": False,
                "live_trading_authorized": False}

    if not isinstance(checks, (list, tuple)) or not checks \
            or len(checks) > MAX_CHECKS:
        # Unbounded caller lists are a CPU/memory DoS; too many checks is
        # unknown, never healthy.
        return result("unknown", [])
    detail, worst = [], 0  # 0 ok, 1 degraded, 2 unknown, 3 unhealthy
    seen = set()
    for check in checks:
        if not isinstance(check, dict) \
                or not isinstance(check.get("name"), str) \
                or not check["name"].strip():
            detail.append({"name": None, "status": "unknown",
                           "reason": "malformed_check"})
            worst = max(worst, 3)
            continue
        name, status = check["name"], check.get("status")
        if len(name) > 256 or name != name.strip() \
                or any(ord(c) < 32 or ord(c) == 127 for c in name):
            detail.append({"name": name, "status": "unknown",
                           "reason": "malformed_check"})
            worst = max(worst, 3)
            continue
        # "api"/" API" is one check reported twice, not two checks.
        if name.casefold() in seen:
            detail.append({"name": name, "status": "unknown",
                           "reason": "duplicate_check"})
            worst = max(worst, 3)
            continue
        seen.add(name.casefold())
        age, max_age = check.get("age_seconds"), check.get("max_age_seconds")
        fresh = all(_finite(v) for v in (age, max_age)) \
            and 0 <= age <= max_age
        if status not in _STATUSES:
            effective, reason, rank = "unknown", "unrecognised_status", 2
        elif not fresh:
            effective, reason, rank = "unknown", "stale_or_undated", 3
        elif status == "ok":
            effective, reason, rank = "ok", "ok", 0
        elif status == "degraded":
            effective, reason, rank = "degraded", "degraded", 1
        elif status == "unknown":
            effective, reason, rank = "unknown", "reported_unknown", 2
        else:
            effective, reason, rank = "down", "reported_down", 3
        detail.append({"name": name, "status": effective, "reason": reason})
        worst = max(worst, rank)
    overall = {0: "healthy", 1: "degraded", 2: "unknown",
               3: "unhealthy"}[worst]
    return result(overall, detail)


def slo_burn_rate(good, total, target, *, alert_threshold=2.0) -> Dict:
    """Error-budget burn rate: observed error ratio / budgeted ratio.

    Burn rate 1.0 consumes the budget exactly as fast as allowed;
    >= ``alert_threshold`` (default 2x, the usual fast-burn page) alerts.
    No events means no evidence: verdict ``unknown``, never ``ok``.
    """
    # Event counts are integers: fractional good/total laundered a
    # ratio with no events behind it.
    for name, value in (("good", good), ("total", total)):
        if type(value) is not int or value > 10 ** 15:
            raise ValueError(f"{name} must be an integer count")
    for name, value in (("target", target),
                        ("alert_threshold", alert_threshold)):
        if not _finite(value):
            raise ValueError(f"{name} must be a finite number")
    if total < 0 or good < 0 or good > total:
        raise ValueError("require 0 <= good <= total")
    if not 0.0 < target < 1.0:
        raise ValueError("target must be in (0, 1), e.g. 0.999")
    if alert_threshold <= 0:
        raise ValueError("alert_threshold must be > 0")
    if total == 0:
        return {"verdict": "unknown", "burn_rate": None, "alert": True,
                "reason": "no_events_observed", "live_execution": False,
                "live_trading_authorized": False}
    error_ratio = 1.0 - good / total
    burn = error_ratio / (1.0 - target)
    alert = burn >= alert_threshold
    return {"verdict": "alert" if alert else "ok", "burn_rate": burn,
            "error_ratio": error_ratio, "budget_ratio": 1.0 - target,
            "alert": alert, "live_execution": False,
            "live_trading_authorized": False}
