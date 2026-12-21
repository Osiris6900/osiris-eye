"""#393 PSI drift verdict (complements control_plane drift monitor).

Population Stability Index over equal-width bins spanning the pooled range.
Baseline and current samples may have different sizes (each histogram is
normalised); requiring equal lengths was statistically wrong. Equal-width
binning is a documented limitation versus quantile binning.
"""
import math
from typing import List


def _sample(name, values):
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError(f"{name} must be a non-empty sequence")
    out = []
    for value in values:
        if isinstance(value, bool) or not math.isfinite(float(value)):
            raise ValueError(f"{name} values must be finite")
        out.append(float(value))
    return out


def psi(base: List[float], cur: List[float], bins: int = 10) -> float:
    base, cur = _sample("base", base), _sample("cur", cur)
    if isinstance(bins, bool) or not isinstance(bins, int) or bins < 2:
        raise ValueError("bins must be an integer >= 2")
    lo, hi = min(base + cur), max(base + cur)
    if hi <= lo:
        return 0.0
    width = (hi - lo) / bins

    def hist(values):
        counts = [0] * bins
        for v in values:
            counts[min(bins - 1, int((v - lo) / width))] += 1
        return [c / len(values) for c in counts]

    pb, pc = hist(base), hist(cur)
    return sum((max(c, 1e-6) - max(b, 1e-6)) * math.log(max(c, 1e-6) / max(b, 1e-6))
               for b, c in zip(pb, pc))


def verdict(v: float) -> str:
    if isinstance(v, bool) or not math.isfinite(float(v)) or v < 0:
        raise ValueError("psi must be finite and non-negative")
    return "stable" if v < 0.1 else ("moderate" if v < 0.25 else "significant")
