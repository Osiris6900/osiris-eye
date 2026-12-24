"""System 64: Strategy Capacity Engine (paper/research scope only).

Estimates how much AUM a strategy can absorb before participation limits
and market impact/slippage erase its expected alpha:

* Per-instrument capacity: ``participation_limit * ADV_notional *
  horizon_days / target_weight`` is the largest AUM whose position in that
  instrument can be built inside the horizon without exceeding the stated
  participation cap.  Strategy capacity is the minimum across instruments
  (the binding instrument is named, never hidden).
* Capacity decay: one-way cost at a given AUM is the weight-averaged
  half-spread plus a square-root market-impact term
  ``impact_coefficient * volatility_bps * sqrt(participation)`` per
  instrument.  Net alpha = gross alpha - cost, so net alpha decays
  monotonically as AUM grows; the decay curve is reported explicitly.
* Recommended maximum AUM is the smaller of the participation capacity
  and the AUM at which net alpha falls to the caller's explicit
  ``min_net_alpha_bps`` floor (solved analytically, since impact grows
  with ``sqrt(AUM)``).

Fail-closed validation, matching the rest of research_lab: bools, NaN,
infinities, string numbers, padded/duplicate instrument ids, unknown
fields, non-positive ADV/weights, weights summing above 1, and vacuous
instrument lists all raise ``ValueError`` instead of being coerced or
silently treated as zero capacity / zero cost.  The model is an
uncalibrated research estimate (``capacity_is_calibrated`` is false);
it authorizes nothing: paper-only, ``live_trading_authorized`` is false,
and no order is routed or sized for a real account.
"""
import math
from typing import Any

_MAX_INSTRUMENTS = 1_000
_INSTRUMENT_FIELDS = frozenset({
    "instrument", "weight", "adv_notional", "volatility_bps",
    "spread_bps", "participation_limit", "horizon_days",
})
# Decay curve is evaluated at these multiples of participation capacity.
_DECAY_MULTIPLES = (0.25, 0.5, 1.0, 2.0, 4.0)


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{label} must be a finite number") from None
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def _clean_instruments(instruments: Any) -> list[dict]:
    if not isinstance(instruments, (list, tuple)) or not instruments:
        raise ValueError("instruments must be a non-empty array")
    if len(instruments) > _MAX_INSTRUMENTS:
        raise ValueError("instruments has too many entries")
    cleaned = []
    seen: set[str] = set()
    total_weight = 0.0
    for row in instruments:
        if not isinstance(row, dict) or set(row) != _INSTRUMENT_FIELDS:
            raise ValueError(
                "instruments[] must be an object with exactly: "
                + ",".join(sorted(_INSTRUMENT_FIELDS)))
        name = row["instrument"]
        if not isinstance(name, str) or not name or name != name.strip() \
                or len(name) > 256 \
                or any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError(
                "instruments[].instrument must be a non-blank string "
                "without padding")
        # "AAPL"/"aapl" are one instrument: case variants split the
        # position across rows and evade the participation breach check.
        if name.casefold() in seen:
            raise ValueError(f"duplicate instrument: {name}")
        seen.add(name.casefold())
        weight = _number(row["weight"], "instruments[].weight")
        adv = _number(row["adv_notional"], "instruments[].adv_notional")
        volatility = _number(row["volatility_bps"],
                             "instruments[].volatility_bps")
        spread = _number(row["spread_bps"], "instruments[].spread_bps")
        limit = _number(row["participation_limit"],
                        "instruments[].participation_limit")
        horizon = _number(row["horizon_days"],
                          "instruments[].horizon_days")
        if not 0.0 < weight <= 1.0:
            raise ValueError("instruments[].weight must be in (0, 1]")
        if adv <= 0.0:
            raise ValueError("instruments[].adv_notional must be positive")
        if volatility < 0.0 or spread < 0.0:
            raise ValueError(
                "instruments[].volatility_bps/spread_bps must be "
                "non-negative")
        if not 0.0 < limit <= 1.0:
            raise ValueError(
                "instruments[].participation_limit must be in (0, 1]")
        if horizon <= 0.0:
            raise ValueError("instruments[].horizon_days must be positive")
        total_weight += weight
        cleaned.append({
            "instrument": name, "weight": weight, "adv_notional": adv,
            "volatility_bps": volatility, "spread_bps": spread,
            "participation_limit": limit, "horizon_days": horizon,
            "capacity_aum": limit * adv * horizon / weight,
        })
    if total_weight > 1.0 + 1e-9:
        raise ValueError("instrument weights must sum to at most 1")
    for row in cleaned:
        if not math.isfinite(row["capacity_aum"]):
            raise ValueError("capacity result is not finite")
    return cleaned


def _cost_bps(rows: list[dict], aum: float, impact_coefficient: float) -> float:
    """Weight-averaged one-way cost (half-spread + sqrt impact) at ``aum``."""
    total = 0.0
    for row in rows:
        participation = (row["weight"] * aum
                         / (row["adv_notional"] * row["horizon_days"]))
        if not math.isfinite(participation):
            raise ValueError("participation result is not finite")
        impact = (impact_coefficient * row["volatility_bps"]
                  * math.sqrt(participation))
        total += row["weight"] * (row["spread_bps"] / 2.0 + impact)
    if not math.isfinite(total):
        raise ValueError("cost result is not finite")
    return total


def strategy_capacity(instruments, *, current_aum, gross_alpha_bps,
                      impact_coefficient, min_net_alpha_bps) -> dict:
    """Capacity, participation breaches, and alpha-decay curve.

    All thresholds are explicit caller inputs; nothing defaults to a
    benign verdict.  Returns a paper/research estimate only.
    """
    rows = _clean_instruments(instruments)
    aum = _number(current_aum, "current_aum")
    gross = _number(gross_alpha_bps, "gross_alpha_bps")
    coefficient = _number(impact_coefficient, "impact_coefficient")
    floor = _number(min_net_alpha_bps, "min_net_alpha_bps")
    if aum < 0.0:
        raise ValueError("current_aum must be non-negative")
    if coefficient < 0.0:
        raise ValueError("impact_coefficient must be non-negative")

    binding = min(rows, key=lambda r: r["capacity_aum"])
    capacity_aum = binding["capacity_aum"]

    per_instrument = []
    breaches = []
    for row in rows:
        participation = (row["weight"] * aum
                         / (row["adv_notional"] * row["horizon_days"]))
        if not math.isfinite(participation):
            raise ValueError("participation result is not finite")
        breached = participation > row["participation_limit"]
        if breached:
            breaches.append(row["instrument"])
        per_instrument.append({
            "instrument": row["instrument"],
            "weight": row["weight"],
            "capacity_aum": row["capacity_aum"],
            "participation_at_current_aum": participation,
            "participation_limit": row["participation_limit"],
            "participation_breached": breached,
        })

    cost_now = _cost_bps(rows, aum, coefficient)
    net_now = gross - cost_now
    if not math.isfinite(net_now):
        raise ValueError("net alpha result is not finite")

    # Alpha-decay limit: cost(AUM) = fixed + k*sqrt(AUM); solve for the
    # AUM where net alpha hits the floor.  If even AUM=0 cannot clear the
    # floor, the alpha capacity is 0 (fail closed, never negative AUM).
    fixed_cost = _cost_bps(rows, 0.0, coefficient)
    headroom = gross - floor - fixed_cost
    if headroom <= 0.0:
        alpha_capacity_aum = 0.0
    elif coefficient == 0.0 or all(r["volatility_bps"] == 0.0 for r in rows):
        alpha_capacity_aum = math.inf
    else:
        # k = d(cost)/d(sqrt(AUM)); recover it from cost at AUM=1.
        k = _cost_bps(rows, 1.0, coefficient) - fixed_cost
        if k > 0.0 and math.isfinite(headroom):
            try:
                alpha_capacity_aum = (headroom / k) ** 2
            except OverflowError:
                alpha_capacity_aum = math.inf
        else:
            # Unbounded alpha capacity (incl. headroom overflow): the
            # participation capacity still binds via recommended below.
            alpha_capacity_aum = math.inf
    recommended = min(capacity_aum, alpha_capacity_aum)
    if not math.isfinite(recommended):
        raise ValueError("capacity result is not finite")

    decay_curve = []
    for multiple in _DECAY_MULTIPLES:
        point_aum = capacity_aum * multiple
        point_cost = _cost_bps(rows, point_aum, coefficient)
        if not math.isfinite(point_aum) \
                or not math.isfinite(gross - point_cost):
            raise ValueError("capacity decay result is not finite")
        decay_curve.append({
            "aum": point_aum,
            "capacity_multiple": multiple,
            "estimated_cost_bps": point_cost,
            "estimated_net_alpha_bps": gross - point_cost,
        })

    utilization = aum / capacity_aum if capacity_aum > 0.0 else None
    if utilization is not None and not math.isfinite(utilization):
        raise ValueError("capacity utilization is not finite")
    within = not breaches and net_now >= floor
    return {
        "schema": "osiris.strategy-capacity.v1",
        "system_id": 64,
        "capacity_aum": capacity_aum,
        "binding_instrument": binding["instrument"],
        "recommended_max_aum": recommended,
        "alpha_capacity_aum": (None if math.isinf(alpha_capacity_aum)
                               else alpha_capacity_aum),
        "current_aum": aum,
        "capacity_utilization": utilization,
        "participation_breaches": breaches,
        "per_instrument": per_instrument,
        "gross_alpha_bps": gross,
        "estimated_cost_bps_at_current_aum": cost_now,
        "estimated_net_alpha_bps_at_current_aum": net_now,
        "min_net_alpha_bps": floor,
        "capacity_decay_curve": decay_curve,
        "verdict": "within_capacity" if within else "exceeds_capacity",
        "capacity_is_calibrated": False,
        "paper_only": True,
        "live_trading_authorized": False,
    }
