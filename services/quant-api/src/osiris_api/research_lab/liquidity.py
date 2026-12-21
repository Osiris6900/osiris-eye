"""#396 Amihud illiquidity + book depth (complements estimated_one_way_cost)."""
import math
from typing import List


def amihud(returns: List[float], volumes: List[float]) -> float:
    if not returns or len(returns) != len(volumes):
        raise ValueError("equal non-empty arrays")
    vals = []
    for r, v in zip(returns, volumes):
        if isinstance(r, bool) or isinstance(v, bool) \
                or not math.isfinite(float(r)) or not math.isfinite(float(v)):
            raise ValueError("values must be finite")
        if v < 0:
            raise ValueError("volumes must be non-negative")
        if v > 0:
            vals.append(abs(r) / v)
    if not vals:
        raise ValueError("at least one positive volume required (no-data fails closed)")
    return sum(vals) / len(vals)


def book_depth(levels: List[float]) -> float:
    if any(isinstance(x, bool) or not math.isfinite(float(x)) or x < 0 for x in levels):
        raise ValueError("levels must be finite and non-negative")
    return float(sum(levels))
