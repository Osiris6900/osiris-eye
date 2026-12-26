"""#396 Liquidity intelligence: Amihud illiquidity with a correct cache.

Paper/research only. Fail-closed: mismatched, empty, non-finite or
zero-volume input raises instead of returning a benign-looking 0.0, and a
cache hit returns the same dict shape as a miss (previously it returned a
bare float and a miss incorrectly reported ``cached=True``).
"""
import hashlib
import math
import struct
import threading
import time

_cache: dict = {}
_cache_lock = threading.Lock()
# Bounded: keys are caller-supplied arrays, so an unbounded cache is a
# memory-exhaustion vector for any authenticated caller.
_MAX_CACHE_ENTRIES = 256
_MAX_OBSERVATIONS = 100_000
# A caller-chosen ttl must not pin a stale liquidity figure forever.
_MAX_TTL_SECONDS = 3600.0


def _validated(returns, volumes):
    if not isinstance(returns, (list, tuple)) or not isinstance(volumes, (list, tuple)):
        raise ValueError("returns and volumes must be sequences")
    if not returns or len(returns) != len(volumes):
        raise ValueError("equal non-empty arrays required")
    if len(returns) > _MAX_OBSERVATIONS:
        raise ValueError("too many observations")
    pairs = []
    for r, v in zip(returns, volumes):
        if isinstance(r, (bool, str, bytes)) or isinstance(v, (bool, str, bytes)):
            raise ValueError("numeric values required")
        try:
            r, v = float(r), float(v)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("numeric values required") from None
        if not (math.isfinite(r) and math.isfinite(v)):
            raise ValueError("values must be finite")
        if v < 0:
            raise ValueError("volumes must be non-negative")
        pairs.append((r, v))
    if not any(v > 0 for _, v in pairs):
        raise ValueError("at least one positive volume required (no-data fails closed)")
    return pairs


def amihud_with_cache(returns, volumes, ttl: float = 60.0) -> dict:
    try:
        ttl_finite = isinstance(ttl, (int, float)) \
            and not isinstance(ttl, bool) and math.isfinite(ttl)
    except OverflowError:  # huge int ttl is invalid, never a crash
        ttl_finite = False
    if not ttl_finite or ttl < 0 or ttl > _MAX_TTL_SECONDS:
        raise ValueError(
            f"ttl must be finite and between 0 and {_MAX_TTL_SECONDS:g}")
    pairs = _validated(returns, volumes)
    # Key by digest, not the pairs themselves: 256 cached keys of up to
    # 100k pairs each retained gigabytes of caller arrays. The digest
    # binds the exact float bits and length without retaining them.
    digest = hashlib.sha256()
    digest.update(struct.pack(">Q", len(pairs)))
    for pair in pairs:
        digest.update(struct.pack(">dd", *pair))
    key = digest.hexdigest()
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and ttl > 0 and now - hit["ts"] < ttl:
            return {"amihud": hit["amihud"], "cached": True,
                    "observations": len(pairs),
                    "observations_used": hit["used"],
                    "zero_volume_excluded": len(pairs) - hit["used"],
                    "coverage": hit["used"] / len(pairs),
                    "live_trading_authorized": False}
    # Zero-volume days are excluded from Amihud by definition, but never
    # silently: a mostly-zero-volume series must not read as full coverage.
    vals = [abs(r) / v for r, v in pairs if v > 0]
    # Scaled mean, as in research_lab.liquidity: the plain sum
    # overflows although the mean of finite ratios is finite.
    scale = max(vals)
    result = scale * (sum(v / scale for v in vals) / len(vals)) if scale else 0.0
    if not math.isfinite(result):
        raise ValueError("amihud result is not finite")
    with _cache_lock:
        _cache.pop(key, None)
        while len(_cache) >= _MAX_CACHE_ENTRIES:
            _cache.pop(next(iter(_cache)))  # evict oldest
        _cache[key] = {"amihud": result, "ts": now, "used": len(vals)}
    return {"amihud": result, "cached": False,
            "observations": len(pairs), "observations_used": len(vals),
            "zero_volume_excluded": len(pairs) - len(vals),
            "coverage": len(vals) / len(pairs),
            "live_trading_authorized": False}
