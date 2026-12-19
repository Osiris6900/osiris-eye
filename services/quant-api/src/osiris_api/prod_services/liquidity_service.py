"""#396 Production liquidity intelligence with caching."""
import time
_cache = {}
def amihud_with_cache(returns, volumes, ttl: float = 60.0) -> dict:
    key = (tuple(returns), tuple(volumes))
    if key in _cache and time.time() - _cache[key]["ts"] < ttl:
        return _cache[key]["result"]
    vals = [abs(r)/v for r, v in zip(returns, volumes) if v > 0]
    result = sum(vals)/len(vals) if vals else 0.0
    _cache[key] = {"result": result, "ts": time.time()}
    return {"amihud": result, "cached": key in _cache}
