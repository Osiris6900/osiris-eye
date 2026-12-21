"""#393 Drift monitoring: PSI with alert + quarantine recommendation.

Recommendation only; actual model quarantine is owned by the control-plane
drift monitor. Paper-only, fail-closed on empty/non-finite samples.
"""
import math

from ..research_lab.drift import psi as _psi, verdict as _verdict


def psi_alert(base, cur, threshold: float = 0.2) -> dict:
    if isinstance(threshold, bool) or not math.isfinite(float(threshold)) \
            or threshold < 0:
        raise ValueError("threshold must be finite and non-negative")
    value = _psi(base, cur)
    alert = value > threshold
    return {"psi": value, "alert": alert, "threshold": threshold,
            "verdict": _verdict(value),
            "quarantine_recommended": alert,
            "live_trading_authorized": False}
