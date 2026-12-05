"""Split-adjust a historical print. Do not touch a paper position.

The exchange print is already on the basis in effect at its event time.
Only splits strictly after that print and at or before the query time are
applied, by dividing the price by the split ratio. A 2-for-1 split (ratio
``2``) halves a pre-split print. Cash dividends and symbol changes are
reported and are not applied to the price. A total-return adjustment is
refused. Nothing here renames a position or credits cash; that is the paper
book, tracked separately. No vendor is contacted and no order is sent.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from .instrument_master import InstrumentMasterStore

_PRICE_ACTIONS = frozenset({"split"})
_REPORTED = frozenset({"cash_dividend", "symbol_change"})


def adjust_historical_print(
    store: InstrumentMasterStore,
    *,
    instrument_id: str,
    price: str,
    event_time: str,
    as_of: str,
    total_return: bool = False,
) -> dict[str, Any]:
    """Return the as-printed price and the split-adjusted price as of ``as_of``."""
    if total_return is not False:
        raise ValueError("total_return_adjustment_not_applied")
    if not isinstance(store, InstrumentMasterStore):
        raise TypeError("instrument_master_required")
    if not isinstance(instrument_id, str) or not instrument_id.strip() or len(instrument_id) > 200:
        raise ValueError("invalid_instrument_id")
    printed = _fraction(price, "price")
    event = _instant(event_time, "event_time")
    query = _instant(as_of, "as_of")
    if query < event:
        raise ValueError("as_of_before_event")
    applied: list[dict[str, str]] = []
    reported: list[dict[str, str]] = []
    factor = Fraction(1)
    for action in _actions_for(store, instrument_id.strip()):
        kind = action.get("action_type")
        effective = _instant(str(action.get("effective_at")), "effective_at")
        if effective <= event or effective > query:
            continue
        content_hash = action.get("content_hash")
        if not isinstance(content_hash, str) or not content_hash:
            raise ValueError("invalid_corporate_action")
        if kind == "split":
            ratio = _fraction(str(action.get("ratio")), "ratio")
            factor *= ratio
            applied.append({
                "action_type": "split",
                "effective_at": effective.isoformat(),
                "ratio": _canonical(ratio),
                "content_hash": content_hash,
            })
        elif kind in _REPORTED:
            reported.append({
                "action_type": kind,
                "effective_at": effective.isoformat(),
                "content_hash": content_hash,
                "reason": (
                    "cash_dividend_not_in_price"
                    if kind == "cash_dividend"
                    else "symbol_change_not_a_price_adjustment"
                ),
            })
        else:
            raise ValueError("unsupported_corporate_action")
    adjusted = printed / factor
    return {
        "instrument_id": instrument_id.strip(),
        "event_time": event.isoformat(),
        "as_of": query.isoformat(),
        "raw_price": _canonical(printed),
        "adjusted_price": _canonical(adjusted),
        "split_factor": _canonical(factor),
        "price_basis": "as_printed" if factor == 1 else "split_adjusted_after_print",
        "splits_applied": applied,
        "not_applied_to_price": reported,
        "paper_position_adjusted": False,
        "total_return_applied": False,
        "vendor_rights_verified": False,
        "live_orders_enabled": False,
    }


def _actions_for(store: InstrumentMasterStore, instrument_id: str) -> list[dict[str, Any]]:
    rows = [
        action for action in store.list_corporate_actions()
        if action.get("instrument_id") == instrument_id
    ]
    rows.sort(key=lambda action: (
        str(action.get("effective_at")),
        str(action.get("action_type")),
        str(action.get("content_hash")),
    ))
    return rows


def _instant(value: str, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid_{field}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid_{field}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"invalid_{field}")
    return parsed.astimezone(timezone.utc)


def _fraction(value: str, field: str) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError(f"invalid_{field}")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"invalid_{field}") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"invalid_{field}")
    return Fraction(number)


def _canonical(value: Fraction) -> str:
    if value <= 0:
        raise ValueError("corporate_action_not_exact")
    try:
        rendered = Decimal(value.numerator) / Decimal(value.denominator)
    except InvalidOperation as exc:
        raise ValueError("corporate_action_not_exact") from exc
    if not rendered.is_finite() or Fraction(rendered) != value:
        raise ValueError("corporate_action_not_exact")
    text = format(rendered, "f")
    if Fraction(Decimal(text)) != value:
        raise ValueError("corporate_action_not_exact")
    return text
