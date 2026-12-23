"""System 10 (Smart Execution Simulator) deepening — schedule planner.

Splits a paper parent quantity into child slices under three classic
schedules over caller-supplied expected interval volumes:

* TWAP  -- equal quantity per interval;
* VWAP  -- proportional to expected interval volume;
* POV   -- a fixed participation rate of expected interval volume,
  front-to-back, which may legitimately fail to complete.

Integer units with largest-remainder rounding, so TWAP/VWAP slices sum
exactly to the parent quantity.  A participation cap is reported per
slice (breaches flagged, never silently clipped for TWAP/VWAP, because
clipping would break the schedule's own definition).

Honest limits: expected volumes are caller assertions, not a forecast
this module validates; no market impact, queue, or broker behaviour is
modelled, and completion of a POV schedule in reality depends on
realised volume.  Paper/research only.
"""
import math
from typing import Dict, List

MAX_INTERVALS = 10_000
MAX_QUANTITY = 10 ** 15
STRATEGIES = ("twap", "vwap", "pov")


def _integer(value, label, *, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be in [{minimum}, {maximum}]")
    return value


def _rate(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{label} must be finite") from None
    if not math.isfinite(number) or not 0.0 < number <= 1.0:
        raise ValueError(f"{label} must be in (0, 1]")
    return number


def _largest_remainder(total: int, weights: List[float]) -> List[int]:
    weight_sum = sum(weights)
    exact = [total * w / weight_sum for w in weights]
    slices = [math.floor(x) for x in exact]
    leftover = total - sum(slices)
    order = sorted(range(len(weights)),
                   key=lambda i: (-(exact[i] - slices[i]), i))
    for i in order[:leftover]:
        slices[i] += 1
    return slices


def plan_execution_schedule(total_quantity, interval_volumes, *,
                            strategy="vwap",
                            max_participation_rate=None) -> Dict:
    """Plan child slices. Raises ValueError on malformed input."""
    total = _integer(total_quantity, "total_quantity",
                     minimum=1, maximum=MAX_QUANTITY)
    if strategy not in STRATEGIES:
        raise ValueError(f"strategy must be one of {STRATEGIES}")
    if not isinstance(interval_volumes, (list, tuple)) \
            or not interval_volumes:
        raise ValueError("interval_volumes must be a non-empty sequence")
    if len(interval_volumes) > MAX_INTERVALS:
        raise ValueError(f"interval_volumes exceeds {MAX_INTERVALS}")
    volumes = [_integer(v, f"interval_volumes[{i}]",
                        minimum=0, maximum=MAX_QUANTITY)
               for i, v in enumerate(interval_volumes)]
    if max_participation_rate is not None:
        max_participation_rate = _rate(max_participation_rate,
                                       "max_participation_rate")
    if strategy == "pov" and max_participation_rate is None:
        raise ValueError("pov strategy requires max_participation_rate")
    if strategy == "vwap" and sum(volumes) == 0:
        raise ValueError("vwap needs at least one positive interval volume")

    if strategy == "twap":
        quantities = _largest_remainder(total, [1.0] * len(volumes))
    elif strategy == "vwap":
        quantities = _largest_remainder(
            total, [float(v) for v in volumes])
    else:  # pov: fixed participation, may not complete
        quantities, remaining = [], total
        for volume in volumes:
            take = min(remaining,
                       math.floor(max_participation_rate * volume))
            quantities.append(take)
            remaining -= take

    slices, cumulative = [], 0
    breaches = 0
    for i, (quantity, volume) in enumerate(zip(quantities, volumes)):
        cumulative += quantity
        participation = quantity / volume if volume else None
        breach = bool(
            max_participation_rate is not None
            and (participation is None and quantity > 0
                 or participation is not None
                 and participation > max_participation_rate))
        breaches += breach
        slices.append({
            "interval": i,
            "quantity": quantity,
            "expected_volume": volume,
            "participation_rate": participation,
            "participation_cap_breach": breach,
            "cumulative_quantity": cumulative,
            "cumulative_fraction": cumulative / total,
        })
    scheduled = sum(quantities)
    return {
        "system": 10,
        "strategy": strategy,
        "total_quantity": total,
        "scheduled_quantity": scheduled,
        "unfilled_quantity": total - scheduled,
        "completes": scheduled == total,
        "intervals": len(volumes),
        "active_intervals": sum(1 for q in quantities if q > 0),
        "participation_cap_breaches": breaches,
        "max_participation_rate": max_participation_rate,
        "slices": slices,
        "expected_volumes_are_caller_assertions": True,
        "market_impact_modelled": False,
        "broker_realism_validated": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "paper_only": True,
    }
