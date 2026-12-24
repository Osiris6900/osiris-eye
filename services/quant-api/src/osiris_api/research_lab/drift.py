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
    if len(values) > 100_000:
        raise ValueError(f"{name} exceeds 100000 values")
    out = []
    for value in values:
        # Strict: strings/None/huge ints must fail as ValueError, not be
        # coerced by float() or escape as TypeError/OverflowError.
        if type(value) not in (int, float) or abs(value) > 1e308 or not math.isfinite(value):
            raise ValueError(f"{name} values must be finite numbers")
        out.append(float(value))
    return out


def psi(base: List[float], cur: List[float], bins: int = 10) -> float:
    base, cur = _sample("base", base), _sample("cur", cur)
    if isinstance(bins, bool) or not isinstance(bins, int) or not 2 <= bins <= 1000:
        raise ValueError("bins must be an integer in [2, 1000]")
    lo, hi = min(base + cur), max(base + cur)
    if hi <= lo:
        return 0.0
    if not math.isfinite(hi - lo):
        # Pooled range overflows (e.g. -1e308..1e308): width=inf made the
        # bin index NaN and crashed. PSI is scale-invariant, so rescale.
        scale = max(abs(lo), abs(hi))
        base = [v / scale for v in base]
        cur = [v / scale for v in cur]
        lo, hi = min(base + cur), max(base + cur)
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
    if type(v) not in (int, float) or v < 0 or abs(v) > 1e308 or not math.isfinite(v):
        raise ValueError("psi must be finite and non-negative")
    return "stable" if v < 0.1 else ("moderate" if v < 0.25 else "significant")
