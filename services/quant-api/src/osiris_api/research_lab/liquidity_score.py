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
not evidence an order of that size can actually be filled.  Freshness
is gated only when the caller supplies ``observed_at_ms`` per
observation plus ``as_of_ms``/``max_age_ms``: stale or future-dated
observations then fail closed, and without timestamps the result says
``stale_data_gate_evaluated: False`` instead of implying fresh data.
The
component scores are returned alongside the composite so no single
number hides a weak leg.  Paper/research only.
"""
import math
import statistics
from typing import Dict, List

MAX_OBSERVATIONS = 10_000
_FIELDS = {"traded_value", "absolute_return", "spread_bps",
           "displayed_depth_value"}
_OPTIONAL_FIELDS = {"observed_at_ms"}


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


def _timestamp_ms(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer (epoch ms)")
    return value


def evaluate_liquidity(observations, *, order_value,
                       max_participation_rate=0.10,
                       as_of_ms=None, max_age_ms=None) -> Dict:
    """Score liquidity for a hypothetical paper order value.

    Each observation: traded_value (>0), absolute_return (>=0, fraction),
    spread_bps (>=0), displayed_depth_value (>=0).  Raises ValueError
    on malformed input (fail-closed, never coerced).
    """
    order = _number(order_value, "order_value", positive=True)
    participation = _number(max_participation_rate,
                            "max_participation_rate", positive=True,
                            maximum=1.0)
    if (as_of_ms is None) != (max_age_ms is None):
        raise ValueError("as_of_ms and max_age_ms must be supplied together")
    as_of = None if as_of_ms is None else _timestamp_ms(as_of_ms, "as_of_ms")
    max_age = None if max_age_ms is None else _timestamp_ms(
        max_age_ms, "max_age_ms")
    if not isinstance(observations, (list, tuple)) or not observations:
        raise ValueError("observations must be a non-empty sequence")
    if len(observations) > MAX_OBSERVATIONS:
        raise ValueError(f"observations exceeds {MAX_OBSERVATIONS}")
    traded, amihud, spreads, depths, observed = [], [], [], [], []
    for i, obs in enumerate(observations):
        if not isinstance(obs, dict) or not _FIELDS <= set(obs) \
                or set(obs) - _FIELDS - _OPTIONAL_FIELDS:
            raise ValueError(
                f"observations[{i}] must have {sorted(_FIELDS)} plus "
                f"optional {sorted(_OPTIONAL_FIELDS)}")
        if "observed_at_ms" in obs:
            observed.append(_timestamp_ms(
                obs["observed_at_ms"], f"observations[{i}].observed_at_ms"))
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
    # Stale-data gate (#396): only evaluated with full timestamps, and
    # then it is fail-closed -- a stale book must not score "liquid".
    gate_evaluated = as_of is not None
    if gate_evaluated:
        if len(observed) != len(observations):
            raise ValueError(
                "observed_at_ms required on every observation when "
                "as_of_ms/max_age_ms are supplied")
        if any(t > as_of for t in observed):
            raise ValueError("observation timestamp is in the future")
        if any(as_of - t > max_age for t in observed):
            raise ValueError("stale liquidity observation (age exceeds "
                             "max_age_ms)")
    median_amihud = statistics.median(amihud)
    median_traded = statistics.median(traded)
    median_spread = statistics.median(spreads)
    median_depth = statistics.median(depths)
    depth_coverage = median_depth / order
    daily_capacity = participation * median_traded
    days_to_liquidate = order / daily_capacity
    if not all(math.isfinite(v) for v in (
            median_traded, median_spread, median_depth, median_amihud,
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
    # Tail guard: medians alone let a minority of catastrophic days
    # (40% of the sample at a 5000 bps spread and zero depth) hide
    # behind a "liquid" verdict. An observation is stressed when its
    # own spread/depth/horizon leg is at the illiquid end; more than
    # a quarter stressed downgrades the verdict one step.
    stressed = sum(
        1 for spread, depth, value in zip(spreads, depths, traded)
        if spread > 100.0 or depth < order
        or participation * value < order / 20.0)
    stressed_fraction = stressed / len(observations)
    if len(observations) < 5:
        verdict = "insufficient_data"
    elif composite >= 70.0:
        verdict = "liquid_for_order_size"
    elif composite >= 40.0:
        verdict = "marginal_for_order_size"
    else:
        verdict = "illiquid_for_order_size"
    tail_guard_applied = False
    if stressed_fraction > 0.25 and verdict == "liquid_for_order_size":
        verdict, tail_guard_applied = "marginal_for_order_size", True
    elif stressed_fraction > 0.25 and verdict == "marginal_for_order_size":
        verdict, tail_guard_applied = "illiquid_for_order_size", True
    implied_move_bps = median_amihud * order * 10_000.0
    if not math.isfinite(implied_move_bps):
        raise ValueError("liquidity result is not finite")
    return {
        "system": 16,
        "observations": len(observations),
        "order_value": order,
        "median_traded_value": median_traded,
        "median_spread_bps": median_spread,
        "median_amihud_ratio": median_amihud,
        "median_displayed_depth_value": median_depth,
        "depth_coverage_ratio": depth_coverage,
        "max_participation_rate": participation,
        "daily_liquidation_capacity": daily_capacity,
        "days_to_liquidate": days_to_liquidate,
        "component_scores": components,
        "composite_score": composite,
        "verdict": verdict,
        "stressed_observations": stressed,
        "stressed_observation_fraction": stressed_fraction,
        "tail_guard_applied": tail_guard_applied,
        # Amihud-implied price move for trading the whole order value
        # at the median impact ratio (heuristic, uncalibrated).
        "amihud_implied_move_bps_for_order": implied_move_bps,
        "distinct_observation_timestamps": (
            len(set(observed)) if observed else None),
        "thresholds_calibrated": False,
        "licensed_depth_feed": False,
        "licensed": False,
        "stale_data_gate_evaluated": gate_evaluated,
        "observations_timestamped": len(observed),
        "newest_observation_age_ms": (as_of - max(observed)
                                      if gate_evaluated and observed
                                      else None),
        "fill_guaranteed": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "paper_only": True,
    }
