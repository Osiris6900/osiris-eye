"""#388 Portfolio stress testing: named shock scenarios + breach report.

Deterministic, paper-only. Shocks are fractional moves bounded below by
-100%; a scenario breaches when its loss exceeds ``loss_limit`` (if given).
"""
import math


def _finite_map(name, value, *, allow_empty=False):
    if not isinstance(value, dict) or (not value and not allow_empty):
        raise ValueError(f"{name} must be a non-empty dict")
    out = {}
    for key, item in value.items():
        if isinstance(item, bool) or not math.isfinite(float(item)):
            raise ValueError(f"{name}[{key!r}] must be finite")
        out[key] = float(item)
    return out


def stress_scenarios(portfolio: dict, scenarios: dict,
                     loss_limit: float | None = None) -> dict:
    portfolio = _finite_map("portfolio", portfolio)
    if not isinstance(scenarios, dict) or not scenarios:
        raise ValueError("scenarios must be a non-empty dict")
    if loss_limit is not None and (isinstance(loss_limit, bool)
                                   or not math.isfinite(float(loss_limit))
                                   or loss_limit < 0):
        raise ValueError("loss_limit must be finite and non-negative")
    results = {}
    for name, shocks in scenarios.items():
        shocks = _finite_map(f"scenarios[{name!r}]", shocks)
        if any(shock < -1.0 for shock in shocks.values()):
            raise ValueError("shocks must be >= -1.0 (-100%)")
        pnl = sum(portfolio.get(s, 0.0) * sh for s, sh in shocks.items())
        results[name] = {"pnl": pnl, "shocks": shocks,
                         "breach": bool(loss_limit is not None and pnl < -loss_limit),
                         "unheld_shocked": sorted(s for s in shocks if s not in portfolio)}
    worst = min(results, key=lambda n: results[n]["pnl"])
    return {"scenarios": results, "portfolio": portfolio,
            "worst_scenario": worst, "worst_pnl": results[worst]["pnl"],
            "loss_limit": loss_limit,
            "breach_count": sum(1 for r in results.values() if r["breach"]),
            "live_execution": False, "live_trading_authorized": False}
