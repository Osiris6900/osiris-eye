"""#395 Brinson-Fachler attribution, multi-period (arithmetic linking).

Each period uses the union of portfolio/benchmark segments so
allocation+selection+interaction reconciles to Rp-Rb per period, including
benchmark-only segments. Arithmetic period sums are reported as such; they
are not geometrically linked compounded returns.
"""
import math

from ..research_lab.attribution import brinson


def brinson_multi_period(periods: list) -> dict:
    if not isinstance(periods, (list, tuple)) or not periods:
        raise ValueError("periods required")
    if len(periods) > 1200:  # 100y of monthly periods; HTTP-reachable bound
        raise ValueError("too many periods")
    totals = {"allocation": 0.0, "selection": 0.0, "interaction": 0.0}
    detail = []
    for period in periods:
        if not isinstance(period, dict):
            raise ValueError("each period must be a dict with wp/wb/rp/rb")
        try:
            result = brinson(period["wp"], period["wb"], period["rp"], period["rb"])
        except KeyError as exc:
            raise ValueError(f"period missing {exc.args[0]}") from exc
        for key in totals:
            totals[key] += result[key]
        detail.append(result)
    totals["total_active"] = sum(totals.values())
    if not all(math.isfinite(v) for v in totals.values()):
        raise ValueError("multi-period attribution result is not finite")
    totals["periods"] = len(periods)
    totals["linking"] = "arithmetic"
    totals["reconciliation_residual"] = max(
        abs(d["reconciliation_residual"]) for d in detail)
    totals["live_trading_authorized"] = False
    return totals
