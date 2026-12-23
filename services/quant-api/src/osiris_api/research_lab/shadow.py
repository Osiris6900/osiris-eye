"""#394 shadow (non-routed) fill sim with fees+slippage. Never routes."""
import math
from typing import Dict
def shadow_fill(side: str, qty: float, price: float,
                slippage_bps: float = 2.0, commission_bps: float = 1.0) -> Dict:
    if side not in ("buy", "sell"): raise ValueError("side must be buy/sell")
    def _finite(x) -> bool:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return False
        try:
            return math.isfinite(x)
        except OverflowError:  # huge int is invalid input, never a crash
            return False
    if any(not _finite(x)
           for x in (qty, price, slippage_bps, commission_bps)):
        raise ValueError("inputs must be finite numbers")
    qty, price = float(qty), float(price)
    slippage_bps, commission_bps = float(slippage_bps), float(commission_bps)
    if qty <= 0 or price <= 0: raise ValueError("qty/price must be positive")
    if not 0 <= slippage_bps <= 10000 or not 0 <= commission_bps <= 10000:
        raise ValueError("bps must be within [0, 10000]")
    slip = price * slippage_bps / 1e4
    fill = price + slip if side == "buy" else price - slip
    if not math.isfinite(fill) or fill <= 0:
        raise ValueError("slippage produces a non-positive fill price")
    fee = fill * qty * commission_bps / 1e4
    if not math.isfinite(fee) or not math.isfinite(fill * qty):
        raise ValueError("fill notional/fee overflow")
    return {"fill_price": fill, "fee": fee, "notional": fill * qty,
            "routed": False, "live_execution": False, "research_primitive": True,
            "live_trading_authorized": False}
