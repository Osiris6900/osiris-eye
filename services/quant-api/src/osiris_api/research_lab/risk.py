"""#382/#388 historical VaR/ES + scenario stress (complements historical_var_es)."""
import math
from typing import List, Dict


def _is_finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # huge int is invalid input, never a crash
        return False


MAX_RETURNS = 100_000
MAX_SYMBOLS = 10_000


def _validated_returns(returns, confidence):
    if not _is_finite_number(confidence) or not 0 < confidence < 1:
        raise ValueError("confidence in (0,1) required")
    if not isinstance(returns, (list, tuple)) or not returns:
        raise ValueError("returns required")
    if len(returns) > MAX_RETURNS:
        raise ValueError(f"returns exceeds {MAX_RETURNS} values")
    if any(not _is_finite_number(x) for x in returns):
        raise ValueError("returns must be finite numbers")
    return sorted(float(x) for x in returns)


def historical_var(returns: List[float], confidence: float = 0.95) -> float:
    r = _validated_returns(returns, confidence)
    idx = int(math.floor((1 - confidence) * (len(r) - 1)))
    return -r[idx]


def historical_es(returns: List[float], confidence: float = 0.95) -> float:
    r = _validated_returns(returns, confidence)
    k = max(1, int(math.ceil((1 - confidence) * len(r))))
    # Scaled mean: sum() of huge-but-finite tail returns overflowed
    # to inf, publishing an infinite expected shortfall.
    return -sum(x / k for x in r[:k])


def _symbol_map(name, values):
    if not isinstance(values, dict) or not values:
        raise ValueError(f"{name} required")
    if len(values) > MAX_SYMBOLS:
        raise ValueError(f"{name} exceeds {MAX_SYMBOLS} symbols")
    out = {}
    for key, value in values.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{name} keys must be non-empty strings")
        symbol = key.strip().upper()
        if symbol in out:
            raise ValueError(f"{name} has duplicate symbol {symbol!r}")
        if not _is_finite_number(value):
            raise ValueError(f"{name} values must be finite")
        out[symbol] = float(value)
    return dict(sorted(out.items()))


def stress(positions: Dict[str, float], shocks: Dict[str, float],
           loss_limit: float = None) -> Dict:
    # Fail closed: every held symbol must be shocked exactly once and no
    # unheld symbol may be shocked, so an omitted position can never be
    # silently treated as a 0% move in a breach report (#388).
    positions = _symbol_map("positions", positions)
    shocks = _symbol_map("shocks", shocks)
    if any(sh < -1.0 for sh in shocks.values()):
        raise ValueError("shocks must be >= -1.0 (-100%)")
    missing = sorted(set(positions) - set(shocks))
    unheld = sorted(set(shocks) - set(positions))
    if missing:
        raise ValueError(f"shocks missing held symbols {missing}")
    if unheld:
        raise ValueError(f"shocks for unheld symbols {unheld}")
    if loss_limit is not None and (not _is_finite_number(loss_limit)
                                   or loss_limit < 0):
        raise ValueError("loss_limit must be finite and non-negative")
    contributions = {s: positions[s] * shocks[s] for s in sorted(shocks)}
    pnl = sum(contributions.values())
    gross = sum(abs(v) for v in positions.values())
    if not math.isfinite(pnl) or not math.isfinite(gross) or not all(
            math.isfinite(c) for c in contributions.values()):
        raise ValueError("scenario P&L is not finite")
    return {"scenario_pnl": pnl, "loss": max(0.0, -pnl),
            "contributions": contributions, "complete": True,
            "gross_exposure": gross,
            "breach": bool(loss_limit is not None and pnl < -loss_limit),
            "loss_limit": loss_limit,
            "live_execution": False, "research_primitive": True,
            "live_trading_authorized": False}
