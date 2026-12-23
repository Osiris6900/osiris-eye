"""System 16 (Liquidity Intelligence) deepening — composite diagnostics.

The existing primitives expose Amihud illiquidity and raw book depth
in isolation.  This module combines caller-supplied daily observations
into the questions a paper desk actually asks before sizing:

* median quoted spread (cost of immediacy);
* median Amihud ratio |return| / traded value (price impact proxy);
* displayed-depth coverage of a hypothetical order value;
* days to liquidate that order at a capped participation rate;
* a transparent, component-wise composite score in [0, 100].

Honest limits: every component threshold is an uncalibrated heuristic,
observations are caller-supplied (no licensed depth/venue feed is read
here), displayed depth can vanish, and the score is a ranking aid --
not evidence an order of that size can actually be filled.  The
component scores are returned alongside the composite so no single
number hides a weak leg.  Paper/research only.
"""
import math
import statistics
from typing import Dict, List

MAX_OBSERVATIONS = 10_000
_FIELDS = {"traded_value", "absolute_return", "spread_bps",
           "displayed_depth_value"}


def _number(value, label, *, positive=False, nonnegative=False,
            maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{label} must be finite") from None
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    if positive and number <= 0:
        raise ValueError(f"{label} must be positive")
    if nonnegative and number < 0:
        raise ValueError(f"{label} must be nonnegative")
    if maximum is not None and number > maximum:
        raise ValueError(f"{label} must be <= {maximum}")
    return number


def _clamp01(value):
    return min(1.0, max(0.0, value))


def evaluate_liquidity(observations, *, order_value,
                       max_participation_rate=0.10) -> Dict:
    """Score liquidity for a hypothetical paper order value.

    Each observation: traded_value (>0), absolute_return (>=0, fraction),
    spread_bps (>=0), displayed_depth_value (>=0).  Raises ValueError
    on malformed input (fail-closed, never coerced).
    """
    order = _number(order_value, "order_value", positive=True)
    participation = _number(max_participation_rate,
                            "max_participation_rate", positive=True,
                            maximum=1.0)
    if not isinstance(observations, (list, tuple)) or not observations:
        raise ValueError("observations must be a non-empty sequence")
    if len(observations) > MAX_OBSERVATIONS:
        raise ValueError(f"observations exceeds {MAX_OBSERVATIONS}")
    traded, amihud, spreads, depths = [], [], [], []
    for i, obs in enumerate(observations):
        if not isinstance(obs, dict) or set(obs) != _FIELDS:
            raise ValueError(
                f"observations[{i}] must have exactly {sorted(_FIELDS)}")
        value = _number(obs["traded_value"],
                        f"observations[{i}].traded_value", positive=True)
        move = _number(obs["absolute_return"],
                       f"observations[{i}].absolute_return",
                       nonnegative=True)
        traded.append(value)
        amihud.append(move / value)
        spreads.append(_number(obs["spread_bps"],
                               f"observations[{i}].spread_bps",
                               nonnegative=True))
        depths.append(_number(obs["displayed_depth_value"],
                              f"observations[{i}].displayed_depth_value",
                              nonnegative=True))

    if any(not math.isfinite(v) for v in amihud):
        raise ValueError("amihud ratio result is not finite")
    median_traded = statistics.median(traded)
    median_spread = statistics.median(spreads)
    median_depth = statistics.median(depths)
    depth_coverage = median_depth / order
    daily_capacity = participation * median_traded
    days_to_liquidate = order / daily_capacity
    if not all(math.isfinite(v) for v in (
            median_traded, median_spread, median_depth,
            depth_coverage, daily_capacity, days_to_liquidate)):
        raise ValueError("liquidity result is not finite")

    # Uncalibrated component heuristics, each in [0, 1], documented so a
    # reader can disagree with the exact shape:
    # spread: 0 bps -> 1, >=100 bps -> 0 (linear).
    spread_score = _clamp01(1.0 - median_spread / 100.0)
    # depth coverage: covering the order once -> 0.5, twice -> 1.
    depth_score = _clamp01(depth_coverage / 2.0)
    # liquidation horizon: same-day -> 1, >=20 days -> 0.
    horizon_score = _clamp01(1.0 - (days_to_liquidate - 1.0) / 19.0) \
        if days_to_liquidate > 1.0 else 1.0
    components = {
        "spread": spread_score,
        "depth_coverage": depth_score,
        "liquidation_horizon": horizon_score,
    }
    composite = 100.0 * sum(components.values()) / len(components)
    if len(observations) < 5:
        verdict = "insufficient_data"
    elif composite >= 70.0:
        verdict = "liquid_for_order_size"
    elif composite >= 40.0:
        verdict = "marginal_for_order_size"
    else:
        verdict = "illiquid_for_order_size"
    return {
        "system": 16,
        "observations": len(observations),
        "order_value": order,
        "median_traded_value": median_traded,
        "median_spread_bps": median_spread,
        "median_amihud_ratio": statistics.median(amihud),
        "median_displayed_depth_value": median_depth,
        "depth_coverage_ratio": depth_coverage,
        "max_participation_rate": participation,
        "daily_liquidation_capacity": daily_capacity,
        "days_to_liquidate": days_to_liquidate,
        "component_scores": components,
        "composite_score": composite,
        "verdict": verdict,
        "thresholds_calibrated": False,
        "licensed_depth_feed": False,
        "fill_guaranteed": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "paper_only": True,
    }
