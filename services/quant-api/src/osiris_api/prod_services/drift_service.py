"""#393 Drift monitoring: PSI with alert + quarantine recommendation.

Recommendation only; actual model quarantine is owned by the control-plane
drift monitor. Paper-only, fail-closed on empty/non-finite samples.
"""
import math

from ..research_lab.drift import psi as _psi, verdict as _verdict


def psi_alert(base, cur, threshold: float = 0.2) -> dict:
    if type(threshold) not in (int, float) or abs(threshold) > 1e308 or not math.isfinite(threshold) \
            or threshold < 0:
        raise ValueError("threshold must be finite and non-negative")
    value = _psi(base, cur)
    alert = value > threshold
    # PSI on a handful of points is noise; never recommend quarantine
    # below the control-plane monitor's minimum sample size.
    sufficient = len(base) >= 8 and len(cur) >= 8
    return {"psi": value, "alert": alert, "threshold": threshold,
            "verdict": _verdict(value),
            "sample_sizes": {"base": len(base), "cur": len(cur)},
            "sufficient_sample": sufficient,
            "quarantine_recommended": alert and sufficient,
            "live_trading_authorized": False}
