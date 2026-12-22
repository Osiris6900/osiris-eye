"""#394 Shadow trading: non-executing fill simulation against a supplied book.

Never routes an order. Fail-closed on an invalid side/quantity, an empty or
crossed book, or non-finite/non-positive levels. Uses the best ask (min) for
buys and best bid (max) for sells regardless of input ordering.
"""
import math


def _levels(book, key):
    raw = book.get(key, [])
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{key} must be a sequence of prices")
    if len(raw) > 10000:
        raise ValueError("book side exceeds 10000 levels")
    levels = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("book levels must be numeric")
        price = float(value)
        if not math.isfinite(price) or price <= 0:
            raise ValueError("book levels must be finite and positive")
        levels.append(price)
    return levels


def shadow_with_book(side: str, qty: float, book: dict,
                     slippage_bps: float = 2.0) -> dict:
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy/sell")
    if isinstance(qty, bool) or not isinstance(qty, (int, float)) \
            or not math.isfinite(qty) or qty <= 0:
        raise ValueError("qty must be finite and positive")
    if isinstance(slippage_bps, bool) or not isinstance(slippage_bps, (int, float)) \
            or not math.isfinite(slippage_bps) or not 0 <= slippage_bps <= 10000:
        raise ValueError("slippage_bps must be finite and non-negative")
    if not isinstance(book, dict):
        raise ValueError("book must be a dict with asks/bids")
    asks, bids = _levels(book, "asks"), _levels(book, "bids")
    if not asks or not bids:
        raise ValueError("both asks and bids required (empty book fails closed)")
    best_ask, best_bid = min(asks), max(bids)
    if best_bid >= best_ask:
        raise ValueError("crossed/locked book fails closed")
    reference = best_ask if side == "buy" else best_bid
    slip = reference * slippage_bps / 1e4
    fill = reference + slip if side == "buy" else reference - slip
    if not math.isfinite(fill) or fill <= 0:
        raise ValueError("slippage produces a non-positive fill price")
    mid = (best_ask + best_bid) / 2
    if not math.isfinite(fill * float(qty)) or not math.isfinite(mid):
        raise ValueError("fill notional overflow")
    return {"fill_price": fill, "reference_price": reference,
            "best_bid": best_bid, "best_ask": best_ask,
            "spread_bps": (best_ask - best_bid) / mid * 1e4,
            "qty": float(qty), "notional": fill * float(qty),
            "routed": False, "live_execution": False,
            "live_trading_authorized": False,
            "book_depth": len(asks) + len(bids)}
