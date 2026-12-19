"""#396 Amihud illiquidity + book depth (complements estimated_one_way_cost)."""
from typing import List
def amihud(returns: List[float], volumes: List[float]) -> float:
    if len(returns) != len(volumes) or not returns: raise ValueError("equal non-empty arrays")
    vals = [abs(r) / v for r, v in zip(returns, volumes) if v > 0]
    return sum(vals) / len(vals) if vals else 0.0
def book_depth(levels: List[float]) -> float:
    if any(x < 0 for x in levels): raise ValueError("levels must be non-negative")
    return float(sum(levels))
