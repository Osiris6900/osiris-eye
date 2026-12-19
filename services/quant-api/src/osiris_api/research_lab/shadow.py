"""#394 shadow (non-routed) fill sim with fees+slippage. Never routes."""
from typing import Dict
def shadow_fill(side: str, qty: float, price: float,
                slippage_bps: float = 2.0, commission_bps: float = 1.0) -> Dict:
    if side not in ("buy", "sell"): raise ValueError("side must be buy/sell")
    if qty <= 0 or price <= 0: raise ValueError("qty/price must be positive")
    slip = price * slippage_bps / 1e4
    fill = price + slip if side == "buy" else price - slip
    fee = fill * qty * commission_bps / 1e4
    return {"fill_price": fill, "fee": fee, "notional": fill * qty,
            "routed": False, "live_execution": False, "research_primitive": True}
