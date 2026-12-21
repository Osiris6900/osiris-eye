"""#395 Brinson-Fachler attribution (complements paper_book_attribution).

Iterates the union of portfolio and benchmark segments: a benchmark-only
segment (portfolio weight 0) contributes allocation, and omitting it broke
the identity allocation+selection+interaction == Rp - Rb. Weights must each
sum to 1 (fail-closed) so the identity is meaningful.
"""
import math
from typing import Dict


def _finite_map(name, value):
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{name} must be a non-empty dict")
    out = {}
    for key, item in value.items():
        if isinstance(item, bool) or not math.isfinite(float(item)):
            raise ValueError(f"{name}[{key!r}] must be finite")
        out[key] = float(item)
    return out


def brinson(wp: Dict[str, float], wb: Dict[str, float],
            rp: Dict[str, float], rb: Dict[str, float]) -> Dict:
    wp, wb = _finite_map("wp", wp), _finite_map("wb", wb)
    rp = {k: float(v) for k, v in rp.items()} if isinstance(rp, dict) else rp
    rb = {k: float(v) for k, v in rb.items()} if isinstance(rb, dict) else rb
    if not isinstance(rp, dict) or not isinstance(rb, dict):
        raise ValueError("rp and rb must be dicts")
    for name, values in (("rp", rp), ("rb", rb)):
        if any(isinstance(v, bool) or not math.isfinite(v) for v in values.values()):
            raise ValueError(f"{name} values must be finite")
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
    return {"allocation": alloc, "selection": sel, "interaction": inter,
            "total_active": total_active,
            "portfolio_return": total_p, "benchmark_return": total_b,
            "reconciliation_residual": total_active - (total_p - total_b),
            "research_primitive": True, "live_trading_authorized": False}
