"""System 63: dedicated network/venue-intelligence module (flagged gap).

Compares caller-supplied venue snapshots on the dimensions that decide
paper execution quality -- latency (p50/p95), fees (maker/taker),
liquidity (displayed depth and size-aware slippage estimate), and
fill quality (fill ratio, adverse-selection bps) -- and ranks eligible
venues by a transparent effective-cost estimate in bps:

    effective = half_spread + taker_fee + slippage(order_size/depth)
              + adverse_selection + latency_penalty(p95)

Fail closed: a venue is *ineligible* (with named reasons, never
silently scored) when its quote is stale, its book is crossed/empty,
depth is zero, or fill-quality/latency data is missing -- unknown
quality is not assumed to be good quality.  Malformed numbers reject
the whole comparison.

Paper-only comparison: no venue is contacted, no order is routed
(``routed`` is always False), and the ranking is not a routing
decision or a licence/entitlement claim.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

SYSTEM_ID = 63
_MAX_VENUES = 100
# 1ms of p95 latency is priced at 0.01 bps in the transparent heuristic.
_LATENCY_BPS_PER_MS = 0.01
# Walking the full displayed depth is priced at half the spread again
# per unit of size/depth, capped to keep the estimate sane.
_MAX_SLIPPAGE_BPS = 500.0


class VenueRejected(ValueError):
    """Venue comparison input cannot be admitted."""


_MAX_PRICE = 1e15
_MAX_BPS = 100_000.0
_MAX_LATENCY_MS = 600_000.0
_MAX_QUANTITY = 1e15
# A caller-supplied staleness budget above one hour defeats the stale
# check entirely; the pipeline's own budget is exactly this cap.
_MAX_QUOTE_AGE_BUDGET_SECONDS = 3600.0


def _number(value: object, field: str, *, minimum: float = 0.0,
            maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise VenueRejected(f"invalid_{field}")
    try:
        number = float(value)
    except OverflowError:  # huge int: fail closed, never crash
        raise VenueRejected(f"invalid_{field}") from None
    if not math.isfinite(number) or number < minimum \
            or (maximum is not None and number > maximum):
        raise VenueRejected(f"invalid_{field}")
    return number


def _optional_number(row: Mapping[str, Any], field: str, *,
                     maximum: float | None = None) -> float | None:
    if row.get(field) is None:
        return None
    return _number(row[field], field, maximum=maximum)


def compare_venues(venues: Any, *, order_size: float = 1.0,
                   max_quote_age_seconds: float = 60.0) -> dict[str, Any]:
    """Rank venue snapshots by effective paper cost; fail closed.

    Each venue: {venue, bid, ask, taker_fee_bps, maker_fee_bps?,
    latency_p50_ms, latency_p95_ms, depth_quantity, fill_ratio,
    adverse_selection_bps, quote_age_seconds, uptime_ratio?}.
    Missing quality fields make the venue ineligible, not average.
    """
    order_size = _number(order_size, "order_size", maximum=_MAX_QUANTITY)
    if order_size <= 0:
        raise VenueRejected("invalid_order_size")
    max_age = _number(max_quote_age_seconds, "max_quote_age_seconds",
                      maximum=_MAX_QUOTE_AGE_BUDGET_SECONDS)
    if not isinstance(venues, list) or not venues \
            or len(venues) > _MAX_VENUES:
        raise VenueRejected("venues_required")

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in venues:
        if not isinstance(row, Mapping):
            raise VenueRejected("venue_must_be_object")
        name = row.get("venue")
        if not isinstance(name, str) or not name.strip() or len(name) > 64 \
                or any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise VenueRejected("invalid_venue_name")
        name = name.strip()
        if name in seen:
            raise VenueRejected(f"duplicate_venue:{name}")
        seen.add(name)
        bid = _number(row.get("bid"), "bid", maximum=_MAX_PRICE)
        ask = _number(row.get("ask"), "ask", maximum=_MAX_PRICE)
        taker_fee = _number(row.get("taker_fee_bps"), "taker_fee_bps",
                            maximum=_MAX_BPS)
        maker_fee = _optional_number(row, "maker_fee_bps", maximum=_MAX_BPS)
        p50 = _optional_number(row, "latency_p50_ms",
                               maximum=_MAX_LATENCY_MS)
        p95 = _optional_number(row, "latency_p95_ms",
                               maximum=_MAX_LATENCY_MS)
        depth = _number(row.get("depth_quantity"), "depth_quantity",
                        maximum=_MAX_QUANTITY)
        fill_ratio = _optional_number(row, "fill_ratio", maximum=1.0)
        adverse = _optional_number(row, "adverse_selection_bps",
                                   maximum=_MAX_BPS)
        age = _number(row.get("quote_age_seconds"), "quote_age_seconds",
                      maximum=31_536_000.0)
        uptime = _optional_number(row, "uptime_ratio", maximum=1.0)

        reasons: list[str] = []
        if bid <= 0 or ask <= 0:
            reasons.append("empty_book")
        elif ask < bid:
            reasons.append("crossed_book")
        if age > max_age:
            reasons.append("stale_quote")
        if depth <= 0:
            reasons.append("no_displayed_depth")
        if p50 is None or p95 is None:
            reasons.append("latency_unknown")
        elif p95 < p50:
            reasons.append("latency_percentiles_inconsistent")
        if fill_ratio is None or adverse is None:
            reasons.append("fill_quality_unknown")
        if uptime is not None and uptime < 0.99:
            reasons.append("uptime_below_threshold")

        mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 else None
        spread_bps = ((ask - bid) / mid * 10_000.0
                      if mid and ask >= bid else None)
        entry: dict[str, Any] = {
            "venue": name, "eligible": not reasons, "reasons": reasons,
            "spread_bps": spread_bps, "taker_fee_bps": taker_fee,
            "maker_fee_bps": maker_fee, "latency_p50_ms": p50,
            "latency_p95_ms": p95, "depth_quantity": depth,
            "fill_ratio": fill_ratio, "adverse_selection_bps": adverse,
            "quote_age_seconds": age, "uptime_ratio": uptime,
            "effective_cost_bps": None, "cost_breakdown_bps": None,
            "liquidity_score": None, "fill_quality_score": None,
            "routed": False,
        }
        if not reasons:
            assert spread_bps is not None and p95 is not None \
                and fill_ratio is not None and adverse is not None
            slippage = min(
                _MAX_SLIPPAGE_BPS,
                (order_size / depth) * max(spread_bps, 1.0))
            breakdown = {
                "half_spread": spread_bps / 2.0,
                "taker_fee": taker_fee,
                "slippage_estimate": slippage,
                "adverse_selection": adverse,
                "latency_penalty": p95 * _LATENCY_BPS_PER_MS,
                "unfilled_penalty": (1.0 - fill_ratio) * spread_bps,
            }
            entry["cost_breakdown_bps"] = breakdown
            effective = sum(breakdown.values())
            if not math.isfinite(effective):
                # Never emit inf/NaN cost: it would corrupt ranking and
                # JSON serialisation downstream.
                entry["eligible"] = False
                entry["reasons"] = [*reasons, "effective_cost_not_finite"]
                entry["cost_breakdown_bps"] = None
                rows.append(entry)
                continue
            entry["effective_cost_bps"] = effective
            entry["liquidity_score"] = depth / (depth + order_size)
            entry["fill_quality_score"] = fill_ratio * (
                1.0 / (1.0 + adverse / 10.0))
        rows.append(entry)

    eligible = sorted((r for r in rows if r["eligible"]),
                      key=lambda r: (r["effective_cost_bps"], r["venue"]))
    for rank, entry in enumerate(eligible, start=1):
        entry["rank"] = rank
    return {
        "system": SYSTEM_ID, "primitive": "venue_intelligence",
        "order_size": order_size,
        "max_quote_age_seconds": max_age,
        "venues": rows,
        "ranked_eligible_venues": [r["venue"] for r in eligible],
        "best_venue": eligible[0]["venue"] if eligible else None,
        "eligible_count": len(eligible),
        "ineligible_count": len(rows) - len(eligible),
        "routed": False, "routing_authorized": False,
        "venue_contacted": False,
        "mode": "paper_only", "execution_enabled": False,
        "live_trading_authorized": False,
    }
