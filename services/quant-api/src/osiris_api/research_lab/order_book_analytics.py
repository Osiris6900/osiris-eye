"""System 9 (Order Book & Market Microstructure) deepening.

Displayed-book analytics over a caller-supplied snapshot: mid / spread,
microprice, top-of-book and cumulative depth imbalance, depth inside
basis-point bands, and a walk-the-book VWAP for a hypothetical paper
quantity on each side.

Honest limits: this is displayed depth only -- no licensed L2/L3 feed,
no hidden/iceberg liquidity, no queue position, and a snapshot says
nothing about how the book moves while an order works.  Band widths
and verdict thresholds are uncalibrated heuristics.  Paper/research
only; nothing here routes or simulates a live order.
"""
import math
from typing import Dict, List

MAX_LEVELS = 500
_BANDS_BPS = (10.0, 25.0, 50.0, 100.0)


def _number(value, label, *, positive=False, nonnegative=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{label} must be finite") from None
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    if positive and number <= 0:
        raise ValueError(f"{label} must be positive")
    if nonnegative and number < 0:
        raise ValueError(f"{label} must be nonnegative")
    return number


def _side(levels, label, *, descending):
    if not isinstance(levels, (list, tuple)) or not levels:
        raise ValueError(f"{label} must be a non-empty sequence of levels")
    if len(levels) > MAX_LEVELS:
        raise ValueError(f"{label} exceeds {MAX_LEVELS} levels")
    parsed = []
    for i, level in enumerate(levels):
        if not isinstance(level, dict) or set(level) != {"price", "quantity"}:
            raise ValueError(
                f"{label}[{i}] must be an object with price and quantity")
        parsed.append((
            _number(level["price"], f"{label}[{i}].price", positive=True),
            _number(level["quantity"], f"{label}[{i}].quantity",
                    positive=True),
        ))
    prices = [p for p, _ in parsed]
    ordered = sorted(prices, reverse=descending)
    if prices != ordered or len(set(prices)) != len(prices):
        direction = "strictly descending" if descending \
            else "strictly ascending"
        raise ValueError(f"{label} prices must be {direction}, no duplicates")
    return parsed


def _imbalance(bid_depth, ask_depth):
    scale = max(bid_depth, ask_depth)
    bid, ask = bid_depth / scale, ask_depth / scale
    return (bid - ask) / (bid + ask)


def _walk(levels, quantity):
    """VWAP to take ``quantity`` from ``levels``; None fields if short."""
    remaining, cost, filled = quantity, 0.0, 0.0
    levels_used = 0
    for price, available in levels:
        if remaining <= 0:
            break
        take = min(available, remaining)
        cost += take * price
        filled += take
        remaining -= take
        levels_used += 1
    return {
        "requested_quantity": quantity,
        "filled_quantity": filled,
        "unfilled_quantity": quantity - filled,
        "fully_filled": remaining == 0,
        "levels_used": levels_used,
        "vwap": cost / filled if filled else None,
        "worst_price": levels[levels_used - 1][0] if levels_used else None,
    }


def evaluate_order_book(bids, asks, *, trade_quantity=None) -> Dict:
    """Score a displayed book snapshot. Raises ValueError if malformed."""
    bid_levels = _side(bids, "bids", descending=True)
    ask_levels = _side(asks, "asks", descending=False)
    best_bid, best_bid_qty = bid_levels[0]
    best_ask, best_ask_qty = ask_levels[0]
    if best_bid >= best_ask:
        raise ValueError("book is crossed or locked (best bid >= best ask)")
    if trade_quantity is not None:
        trade_quantity = _number(trade_quantity, "trade_quantity",
                                 positive=True)

    spread = best_ask - best_bid
    # Overflow-stable forms: (bid+ask)/2 and the cross-weighted
    # microprice overflow to inf/NaN for huge-but-finite inputs.
    mid = best_bid + spread / 2.0
    # Microprice weights each side's price by the opposite side's size:
    # a heavy bid queue pulls fair value toward the ask.
    # Scale quantities before ratio arithmetic: 1e308 + 1e308 overflows to
    # inf, which silently pinned microprice to the bid and imbalance to 0.
    _qscale = max(best_bid_qty, best_ask_qty)
    _bid_q, _ask_q = best_bid_qty / _qscale, best_ask_qty / _qscale
    microprice = best_bid + spread * (_bid_q / (_bid_q + _ask_q))
    bid_depth = sum(q for _, q in bid_levels)
    ask_depth = sum(q for _, q in ask_levels)
    bands = []
    for band in _BANDS_BPS:
        fraction = band / 10_000.0
        bands.append({
            "band_bps": band,
            "bid_quantity": sum(q for p, q in bid_levels
                                if p >= mid * (1.0 - fraction)),
            "ask_quantity": sum(q for p, q in ask_levels
                                if p <= mid * (1.0 + fraction)),
        })
    bid_depth_value = sum(p * q for p, q in bid_levels)
    ask_depth_value = sum(p * q for p, q in ask_levels)
    if not all(math.isfinite(v) for v in (
            mid, spread, microprice, bid_depth, ask_depth,
            bid_depth_value, ask_depth_value)):
        raise ValueError("order book result is not finite")
    result: Dict = {
        "system": 9,
        "best_bid": best_bid, "best_ask": best_ask,
        "mid_price": mid,
        "spread": spread,
        "spread_bps": spread / mid * 10_000.0,
        "microprice": microprice,
        "microprice_offset_bps": (microprice - mid) / mid * 10_000.0,
        "top_of_book_imbalance": (_bid_q - _ask_q) / (_bid_q + _ask_q),
        "depth_imbalance": _imbalance(bid_depth, ask_depth),
        "bid_levels": len(bid_levels), "ask_levels": len(ask_levels),
        "bid_depth_quantity": bid_depth, "ask_depth_quantity": ask_depth,
        "bid_depth_value": bid_depth_value,
        "ask_depth_value": ask_depth_value,
        "depth_bands": bands,
        "displayed_depth_only": True,
        "licensed_l2_l3_book": False,
        "thresholds_calibrated": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "paper_only": True,
    }
    if trade_quantity is not None:
        buy = _walk(ask_levels, trade_quantity)
        sell = _walk(bid_levels, trade_quantity)
        for walk in (buy, sell):
            if walk["vwap"] is not None \
                    and not math.isfinite(walk["vwap"]):
                raise ValueError("walk-the-book result is not finite")
        for walk, sign in ((buy, 1.0), (sell, -1.0)):
            walk["slippage_vs_mid_bps"] = (
                sign * (walk["vwap"] - mid) / mid * 10_000.0
                if walk["vwap"] is not None else None)
        result["walk_the_book"] = {"buy": buy, "sell": sell}
    return result
