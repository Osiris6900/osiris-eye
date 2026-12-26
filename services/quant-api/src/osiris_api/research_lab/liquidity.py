"""#396 Amihud illiquidity + book depth (complements estimated_one_way_cost).

Fail-closed: only real int/float observations in a list/tuple are accepted
(strings/bools/None/generators must not launder through float() or silently
sum to a benign 0.0), empty input is no-data rather than zero depth, and a
non-finite result raises instead of returning inf.
"""
import math
from typing import List

_MAX_OBSERVATIONS = 100_000


def _strict_series(values, label: str) -> List[float]:
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError(f"{label} must be a non-empty array")
    if len(values) > _MAX_OBSERVATIONS:
        raise ValueError(f"{label} has too many observations")
    out = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{label} values must be numeric")
        try:
            number = float(value)
        except OverflowError:
            raise ValueError(f"{label} values must be finite") from None
        if not math.isfinite(number):
            raise ValueError(f"{label} values must be finite")
        out.append(number)
    return out


def amihud(returns: List[float], volumes: List[float]) -> float:
    rets = _strict_series(returns, "returns")
    vols = _strict_series(volumes, "volumes")
    if len(rets) != len(vols):
        raise ValueError("equal non-empty arrays")
    vals = []
    for r, v in zip(rets, vols):
        if v < 0:
            raise ValueError("volumes must be non-negative")
        if v > 0:
            vals.append(abs(r) / v)
    if not vals:
        raise ValueError("at least one positive volume required (no-data fails closed)")
    # Scaled mean: sum(vals) overflows for individually-finite ratios
    # (1e308 + 1e308) although their mean is finite and well defined.
    scale = max(vals)
    result = scale * (sum(v / scale for v in vals) / len(vals)) if scale else 0.0
    if not math.isfinite(result):
        raise ValueError("amihud result is not finite")
    return result


def book_depth(levels: List[float]) -> float:
    vals = _strict_series(levels, "levels")
    if any(x < 0 for x in vals):
        raise ValueError("levels must be finite and non-negative")
    result = float(sum(vals))
    if not math.isfinite(result):
        raise ValueError("book depth result is not finite")
    return result
