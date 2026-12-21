"""#396 Liquidity intelligence: Amihud illiquidity with a correct cache.

Paper/research only. Fail-closed: mismatched, empty, non-finite or
zero-volume input raises instead of returning a benign-looking 0.0, and a
cache hit returns the same dict shape as a miss (previously it returned a
bare float and a miss incorrectly reported ``cached=True``).
"""
import math
import time

_cache: dict = {}


def _validated(returns, volumes):
    if not isinstance(returns, (list, tuple)) or not isinstance(volumes, (list, tuple)):
        raise ValueError("returns and volumes must be sequences")
    if not returns or len(returns) != len(volumes):
        raise ValueError("equal non-empty arrays required")
    pairs = []
    for r, v in zip(returns, volumes):
        if isinstance(r, bool) or isinstance(v, bool):
            raise ValueError("numeric values required")
        r, v = float(r), float(v)
        if not (math.isfinite(r) and math.isfinite(v)):
            raise ValueError("values must be finite")
        if v < 0:
            raise ValueError("volumes must be non-negative")
        pairs.append((r, v))
    if not any(v > 0 for _, v in pairs):
        raise ValueError("at least one positive volume required (no-data fails closed)")
    return pairs


def amihud_with_cache(returns, volumes, ttl: float = 60.0) -> dict:
    if not math.isfinite(ttl) or ttl < 0:
        raise ValueError("ttl must be finite and non-negative")
    pairs = _validated(returns, volumes)
    key = tuple(pairs)
    now = time.time()
    hit = _cache.get(key)
    if hit is not None and ttl > 0 and now - hit["ts"] < ttl:
        return {"amihud": hit["amihud"], "cached": True,
                "observations": len(pairs), "live_trading_authorized": False}
    vals = [abs(r) / v for r, v in pairs if v > 0]
    result = sum(vals) / len(vals)
    _cache[key] = {"amihud": result, "ts": now}
    return {"amihud": result, "cached": False,
            "observations": len(pairs), "live_trading_authorized": False}
