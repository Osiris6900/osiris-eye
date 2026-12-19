"""#393 PSI drift verdict (complements population_stability_index)."""
import math
from typing import List
def psi(base: List[float], cur: List[float], bins: int = 10) -> float:
    if len(base) != len(cur) or not base: raise ValueError("equal non-empty arrays")
    lo, hi = min(base + cur), max(base + cur)
    if hi <= lo: return 0.0
    width = (hi - lo) / bins
    def hist(a):
        h = [0] * bins
        for v in a: h[min(bins - 1, int((v - lo) / width))] += 1
        return [c / len(a) for c in h]
    pb, pc = hist(base), hist(cur)
    return sum((max(c,1e-6) - max(b,1e-6)) * math.log(max(c,1e-6)/max(b,1e-6)) for b, c in zip(pb, pc))
def verdict(v: float) -> str:
    return "stable" if v < 0.1 else ("moderate" if v < 0.25 else "significant")
