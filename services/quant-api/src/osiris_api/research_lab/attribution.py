"""#395 Brinson-Fachler attribution (complements paper_book_attribution).

Iterates the union of portfolio and benchmark segments: a benchmark-only
segment (portfolio weight 0) contributes allocation, and omitting it broke
the identity allocation+selection+interaction == Rp - Rb. Weights must each
sum to 1 (fail-closed) so the identity is meaningful.
"""
import math
from typing import Dict


def _is_finite(item) -> bool:
    if isinstance(item, bool) or not isinstance(item, (int, float)):
        return False
    try:
        return math.isfinite(item)
    except OverflowError:  # huge int is invalid input, never a crash
        return False


def _segment(key, name):
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"{name} segment keys must be non-empty strings")
    return key.strip()


MAX_SEGMENTS = 10_000


def _finite_map(name, value):
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{name} must be a non-empty dict")
    if len(value) > MAX_SEGMENTS:
        raise ValueError(f"{name} exceeds {MAX_SEGMENTS} segments")
    out = {}
    for key, item in value.items():
        segment = _segment(key, name)
        if segment in out:
            raise ValueError(f"{name} has duplicate segment {segment!r}")
        if not _is_finite(item):
            raise ValueError(f"{name}[{key!r}] must be finite")
        out[segment] = float(item)
    return out


def brinson(wp: Dict[str, float], wb: Dict[str, float],
            rp: Dict[str, float], rb: Dict[str, float]) -> Dict:
    wp, wb = _finite_map("wp", wp), _finite_map("wb", wb)
    if not isinstance(rp, dict) or not isinstance(rb, dict):
        raise ValueError("rp and rb must be dicts")
    if len(rp) > MAX_SEGMENTS or len(rb) > MAX_SEGMENTS:
        raise ValueError(f"returns exceed {MAX_SEGMENTS} segments")
    # Validate before float(): float(True) == 1.0 would launder a bool.
    # Return segments are normalised the same way as weight segments, and
    # a return for a segment in neither weight map is not silently
    # dropped: it means the inputs do not describe the same portfolio.
    cleaned = {}
    for name, values in (("rp", rp), ("rb", rb)):
        out = {}
        for key, item in values.items():
            segment = _segment(key, name)
            if segment in out:
                raise ValueError(f"{name} has duplicate segment {segment!r}")
            if not _is_finite(item):
                raise ValueError(f"{name} values must be finite")
            out[segment] = float(item)
        cleaned[name] = out
    rp, rb = cleaned["rp"], cleaned["rb"]
    known = set(wp) | set(wb)
    for name, values in (("rp", rp), ("rb", rb)):
        unknown = sorted(set(values) - known)
        if unknown:
            raise ValueError(f"{name} has returns for unweighted segments {unknown}")
    # A missing return for a weighted segment is missing data, not 0.0.
    # (Zero-weight segments may omit returns: benchmark-only allocation.)
    if any(w != 0 and seg not in rp for seg, w in wp.items()) \
            or any(w != 0 and seg not in rb for seg, w in wb.items()):
        raise ValueError("returns required for every weighted segment")
    for name, weights in (("wp", wp), ("wb", wb)):
        if abs(sum(weights.values()) - 1.0) > 1e-6:
            raise ValueError(f"{name} weights must sum to 1")
    segments = set(wp) | set(wb)
    total_p = sum(wp.get(s, 0.0) * rp.get(s, 0.0) for s in segments)
    total_b = sum(wb.get(s, 0.0) * rb.get(s, 0.0) for s in segments)
    alloc = sel = inter = 0.0
    for s in segments:
        wpi, wbi = wp.get(s, 0.0), wb.get(s, 0.0)
        rpi, rbi = rp.get(s, 0.0), rb.get(s, 0.0)
        alloc += (wpi - wbi) * (rbi - total_b)
        sel += wbi * (rpi - rbi)
        inter += (wpi - wbi) * (rpi - rbi)
    total_active = alloc + sel + inter
    if not all(math.isfinite(x) for x in
               (alloc, sel, inter, total_active, total_p, total_b)):
        raise ValueError("attribution result is not finite")
    return {"allocation": alloc, "selection": sel, "interaction": inter,
            "total_active": total_active,
            "portfolio_return": total_p, "benchmark_return": total_b,
            "reconciliation_residual": total_active - (total_p - total_b),
            "research_primitive": True, "live_trading_authorized": False}
