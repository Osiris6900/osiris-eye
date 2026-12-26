"""Conservative paper-execution assumption profiles and scenario evaluation (#370).

These are explicitly UNCALIBRATED conservative defaults, not venue data, not a
broker fee schedule and not evidence of real execution quality. They exist so
paper scenarios cannot silently assume zero spread, zero impact, zero fees,
unlimited displayed depth, margin borrowing or short-sale borrow. Venue/queue/
impact calibration and authorized paper-broker comparison remain external
(see docs/external-packets/370-paper-broker-reconciliation-worksheet.md).

Margin/borrow model is cash-only, matching paper_collateral: margin_loan is
always zero, borrow is unavailable, and any scenario that would need either
(or would drive cash/position negative) is rejected, never financed.
Live trading is never authorized by this module.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from fractions import Fraction
from math import isqrt
from typing import Any

MODEL = "conservative-paper-realism-v1"
CALIBRATION_STATUS = "uncalibrated_conservative_default"

# participation/impact are in basis points of displayed depth. Impact uses a
# square-root participation law: impact_bps = coeff * sqrt(fill / depth).
PROFILES: dict[str, dict[str, Any]] = {
    "crypto": {
        "half_spread_floor_bps": "15",
        "impact_coefficient_bps": "50",
        "participation_cap_bps": 1000,
        "fee_bps": "60",
        "min_fee": "0",
        "min_latency_ms": 250,
        "max_book_age_ms": 5000,
    },
    "equity": {
        "half_spread_floor_bps": "10",
        "impact_coefficient_bps": "30",
        "participation_cap_bps": 1000,
        "fee_bps": "5",
        "min_fee": "1",
        "min_latency_ms": 100,
        "max_book_age_ms": 5000,
    },
}


def _decimal(value: Any, field: str, *, positive: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError(f"invalid_{field}")
    if isinstance(value, str) and len(value) > 128:
        raise ValueError(f"invalid_{field}")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"invalid_{field}") from exc
    if not number.is_finite() or number < 0 or (positive and number == 0):
        raise ValueError(f"invalid_{field}")
    if abs(number.as_tuple().exponent) > 1000 or number > Decimal("1e15"):
        raise ValueError(f"invalid_{field}")
    return number


def profile_for(asset_class: Any) -> dict[str, Any]:
    """Unknown asset classes fail closed; there is no optimistic default."""
    if not isinstance(asset_class, str) or asset_class not in PROFILES:
        raise ValueError("unknown_asset_class_no_realism_profile")
    return {
        **PROFILES[asset_class],
        "asset_class": asset_class,
        "model": MODEL,
        "calibration_status": CALIBRATION_STATUS,
        "margin_model": "cash_fully_funded",
        "margin_loan": "0",
        "borrow_available": False,
        "live_trading_authorized": False,
    }


def _sqrt_fraction(value: Fraction) -> Fraction:
    """Floor sqrt of a non-negative Fraction at 1e-9 resolution (never overstates fill quality less)."""
    scaled = value * 10**18
    return Fraction(isqrt(scaled.numerator // scaled.denominator), 10**9)


def _fee(profile: dict[str, Any], notional: Fraction) -> Decimal:
    raw = notional * Fraction(Decimal(profile["fee_bps"])) / 10_000
    raw = max(raw, Fraction(Decimal(profile["min_fee"])))
    # Fees round UP: a scenario may never understate its own costs. Exact
    # integer ceiling to the quantum: Decimal division/quantize under the
    # default 28-digit context raised InvalidOperation (and could round
    # down) once qty*price pushed the fee past 28 significant digits.
    units = -(-raw.numerator * 10**8 // raw.denominator)
    return Decimal(f"{units // 10**8}.{units % 10**8:08d}")


def _ms(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= 86_400_000:
        raise ValueError(f"invalid_{field}")
    return value


def evaluate_scenario(
    *, asset_class: Any, side: Any, quantity: Any, reference_price: Any,
    displayed_depth_quantity: Any = None, available_cash: Any = "0",
    held_quantity: Any = "0", allow_partial: bool = False,
    book_age_ms: Any = None, latency_ms: Any = None,
) -> dict[str, Any]:
    """Evaluate one paper order against the conservative profile.

    Returns a filled/partially_filled/rejected scenario. Rejection is the
    outcome whenever depth is unknown, participation would exceed the cap
    without partial fills, cash (including fees) is insufficient, a sell
    exceeds holdings (no borrow), or fees would consume sell proceeds.
    Resulting cash and position are never negative.
    """
    profile = profile_for(asset_class)
    if side not in ("BUY", "SELL"):
        raise ValueError("invalid_side")
    if type(allow_partial) is not bool:
        raise ValueError("invalid_allow_partial")
    book_age = _ms(book_age_ms, "book_age_ms")
    latency = _ms(latency_ms, "latency_ms")
    qty = _decimal(quantity, "quantity", positive=True)
    price = _decimal(reference_price, "reference_price", positive=True)
    cash = _decimal(available_cash, "available_cash")
    held = _decimal(held_quantity, "held_quantity")

    base: dict[str, Any] = {
        "model": MODEL,
        "asset_class": asset_class,
        "side": side,
        "calibration_status": CALIBRATION_STATUS,
        "margin_model": "cash_fully_funded",
        "margin_loan": "0",
        "borrow_available": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "broker_order_submitted": False,
        "book_age_ms": book_age,
        "latency_ms": latency,
        # Freshness is only gated when the caller supplies both ages;
        # say so instead of implying a checked book.
        "freshness_evaluated": book_age is not None and latency is not None,
        "available_cash_before": format(cash.normalize(), "f"),
        "held_quantity_before": format(held.normalize(), "f"),
        "max_book_age_ms": profile["max_book_age_ms"],
        "min_latency_ms": profile["min_latency_ms"],
    }

    def rejected(reason: str) -> dict[str, Any]:
        return {**base, "outcome": "rejected", "reason": reason,
                "filled_quantity": "0", "unfilled_quantity": format(qty.normalize(), "f"),
                "execution_price": None, "fee": "0",
                "cash_after": format(cash.normalize(), "f"),
                "position_after": format(held.normalize(), "f")}

    if book_age is not None and book_age > profile["max_book_age_ms"]:
        return rejected("book_stale_beyond_profile_max_age")
    if latency is not None and latency < profile["min_latency_ms"]:
        return rejected("latency_below_profile_minimum")
    if displayed_depth_quantity is None:
        return rejected("displayed_depth_unknown_fail_closed")
    depth = _decimal(displayed_depth_quantity, "displayed_depth_quantity", positive=True)

    cap_qty = Fraction(depth) * profile["participation_cap_bps"] / 10_000
    fill = min(Fraction(qty), cap_qty)
    if fill <= 0:
        return rejected("no_executable_depth_at_participation_cap")
    if fill < Fraction(qty) and not allow_partial:
        return rejected("participation_cap_exceeded_partial_not_allowed")

    participation = fill / Fraction(depth)
    adverse_bps = (
        Fraction(Decimal(profile["half_spread_floor_bps"]))
        + Fraction(Decimal(profile["impact_coefficient_bps"])) * _sqrt_fraction(participation)
    )
    sign = 1 if side == "BUY" else -1
    exec_price = Fraction(price) * (1 + sign * adverse_bps / 10_000)
    if exec_price <= 0:
        return rejected("adverse_price_non_positive")
    notional = fill * exec_price
    fee = _fee(profile, notional)

    if side == "BUY":
        total = notional + Fraction(fee)
        if total > Fraction(cash):
            return rejected("insufficient_cash_including_fees_no_margin")
        cash_after = Fraction(cash) - total
        position_after = Fraction(held) + fill
    else:
        if fill > Fraction(held):
            return rejected("insufficient_position_borrow_unavailable")
        if Fraction(fee) >= notional:
            return rejected("fee_exceeds_sell_proceeds")
        cash_after = Fraction(cash) + notional - Fraction(fee)
        position_after = Fraction(held) - fill
    if cash_after < 0 or position_after < 0:  # defensive; checks above preclude it
        return rejected("negative_balance_prevented")

    def dec(value: Fraction) -> str:
        # 60-digit context: the default 28 truncated huge notionals/cash.
        from decimal import localcontext
        with localcontext() as ctx:
            ctx.prec = 60
            return format(
                (Decimal(value.numerator) / Decimal(value.denominator)).normalize(),
                "f")

    return {
        **base,
        "outcome": "filled" if fill == Fraction(qty) else "partially_filled",
        "reason": None,
        "filled_quantity": dec(fill),
        "unfilled_quantity": dec(Fraction(qty) - fill),
        "reference_price": format(price.normalize(), "f"),
        "execution_price": dec(exec_price),
        "adverse_bps": dec(adverse_bps),
        "participation_bps": dec(participation * 10_000),
        "fee": format(fee.normalize(), "f"),
        "notional": dec(notional),
        "cash_after": dec(cash_after),
        "position_after": dec(position_after),
    }


def assumption_floor_check(
    *, asset_class: Any, fee: Any, notional: Any, slippage_bps: Any,
) -> dict[str, Any]:
    """Flag caller assumptions that are more optimistic than the profile floor.

    Disclosure only: it never rewrites an order. Callers that need binding
    economics use evaluate_scenario.
    """
    profile = profile_for(asset_class)
    fee_d = _decimal(fee, "fee")
    notional_d = _decimal(notional, "notional")
    slippage_d = _decimal(slippage_bps, "slippage_bps")
    fee_floor = _fee(profile, Fraction(notional_d))
    spread_floor = Decimal(profile["half_spread_floor_bps"])
    below = []
    if fee_d < fee_floor:
        below.append("fee_below_conservative_floor")
    if slippage_d < spread_floor:
        below.append("slippage_below_half_spread_floor")
    return {
        "model": MODEL,
        "asset_class": asset_class,
        "calibration_status": CALIBRATION_STATUS,
        "fee_floor": format(fee_floor.normalize(), "f"),
        "half_spread_floor_bps": profile["half_spread_floor_bps"],
        "assumptions_below_conservative_floor": bool(below),
        "below_floor": below,
        "live_trading_authorized": False,
    }


def scenario_order_terms(scenario: Any) -> dict[str, Any]:
    """Bind an evaluate_scenario result to paper-ledger order terms (#364/#370).

    The ledger accepts caller-supplied price/fee, so without this binding a
    caller could evaluate a conservative scenario and then submit a cheaper
    zero-fee, zero-slippage order. Terms are therefore derived only from a
    filled/partially_filled scenario whose economics still meet the profile
    floors: adverse execution price versus the reference, fee at or above
    the conservative floor, cash-only margin, and every live/broker flag
    false. A rejected or tampered scenario raises instead of producing
    terms. The unfilled remainder is reported, never silently ordered.
    """
    if not isinstance(scenario, dict):
        raise ValueError("invalid_scenario")
    if scenario.get("model") != MODEL:
        raise ValueError("invalid_scenario_model")
    if scenario.get("calibration_status") != CALIBRATION_STATUS:
        raise ValueError("invalid_scenario_calibration_status")
    if scenario.get("outcome") not in ("filled", "partially_filled"):
        raise ValueError("scenario_not_executable")
    for flag in ("live_execution", "live_trading_authorized",
                 "broker_order_submitted", "borrow_available"):
        if scenario.get(flag) is not False:
            raise ValueError(f"scenario_flag_not_false:{flag}")
    if scenario.get("margin_model") != "cash_fully_funded" \
            or scenario.get("margin_loan") != "0":
        raise ValueError("scenario_margin_not_cash_only")
    side = scenario.get("side")
    if side not in ("BUY", "SELL"):
        raise ValueError("invalid_side")
    filled = _decimal(scenario.get("filled_quantity"), "filled_quantity", positive=True)
    unfilled = _decimal(scenario.get("unfilled_quantity"), "unfilled_quantity")
    if (scenario["outcome"] == "filled") != (unfilled == 0):
        raise ValueError("scenario_outcome_quantity_mismatch")
    reference = _decimal(scenario.get("reference_price"), "reference_price", positive=True)
    execution = _decimal(scenario.get("execution_price"), "execution_price", positive=True)
    fee = _decimal(scenario.get("fee"), "fee")
    cash_after = _decimal(scenario.get("cash_after"), "cash_after")
    position_after = _decimal(scenario.get("position_after"), "position_after")
    adverse = execution > reference if side == "BUY" else execution < reference
    if not adverse:
        raise ValueError("scenario_price_not_adverse_to_reference")
    # Internal-consistency binding: the economics fields evaluate_scenario
    # emits must agree with each other, so a tampered filled quantity /
    # price cannot ride on stale notional, adverse_bps or participation.
    # (A fully self-consistent forgery is still caller-supplied data; this
    # catches inconsistent edits and out-of-profile participation.)
    profile = profile_for(scenario.get("asset_class"))
    book_age = _ms(scenario.get("book_age_ms"), "book_age_ms")
    latency = _ms(scenario.get("latency_ms"), "latency_ms")
    if book_age is not None and book_age > profile["max_book_age_ms"]:
        raise ValueError("scenario_book_stale_beyond_profile_max_age")
    if latency is not None and latency < profile["min_latency_ms"]:
        raise ValueError("scenario_latency_below_profile_minimum")
    notional = _decimal(scenario.get("notional"), "notional", positive=True)
    expected_notional = filled * execution
    if abs(notional - expected_notional) > max(
            Decimal("0.00000001"), expected_notional * Decimal("1e-9")):
        raise ValueError("scenario_notional_inconsistent")
    adverse_bps = _decimal(scenario.get("adverse_bps"), "adverse_bps",
                           positive=True)
    implied_bps = abs(execution - reference) / reference * 10_000
    if abs(adverse_bps - implied_bps) > max(
            Decimal("0.000001"), implied_bps * Decimal("1e-6")):
        raise ValueError("scenario_adverse_bps_inconsistent")
    participation_bps = _decimal(
        scenario.get("participation_bps"), "participation_bps",
        positive=True)
    if participation_bps > profile["participation_cap_bps"]:
        raise ValueError("scenario_participation_above_cap")
    max_adverse = (
        Fraction(Decimal(profile["half_spread_floor_bps"]))
        + Fraction(Decimal(profile["impact_coefficient_bps"]))
        * _sqrt_fraction(Fraction(participation_bps) / 10_000))
    if Fraction(adverse_bps) > max_adverse + Fraction(1, 10**6):
        raise ValueError("scenario_adverse_bps_above_profile")
    # ...and not below it either: checking only the ceiling let a tampered
    # scenario claim cap-level participation while paying barely the
    # half-spread floor, silently evading the profile's impact charge.
    # evaluate_scenario floors its sqrt at 1e-9, so allow that slack only.
    if Fraction(adverse_bps) < max_adverse - Fraction(1, 10**6):
        raise ValueError("scenario_adverse_bps_below_profile_impact")
    # Cash/position-after must follow from the stated starting balances
    # and the bound notional/fee: without this, a tampered cash_after
    # rode through as the ledger's expected outcome.
    cash_before = _decimal(scenario.get("available_cash_before"),
                           "available_cash_before")
    held_before = _decimal(scenario.get("held_quantity_before"),
                           "held_quantity_before")
    if side == "BUY":
        expected_cash = cash_before - notional - fee
        expected_position = held_before + filled
    else:
        expected_cash = cash_before + notional - fee
        expected_position = held_before - filled
    for label, actual, expected in (
            ("cash_after", cash_after, expected_cash),
            ("position_after", position_after, expected_position)):
        if abs(actual - expected) > max(
                Decimal("0.00000001"), abs(expected) * Decimal("1e-9")):
            raise ValueError(f"scenario_{label}_inconsistent")
    if expected_cash < 0 or expected_position < 0:
        raise ValueError("scenario_negative_balance")
    floor = assumption_floor_check(
        asset_class=scenario.get("asset_class"), fee=format(fee, "f"),
        notional=format(filled * execution, "f"),
        slippage_bps=format(abs(execution - reference) / reference * 10_000, "f"),
    )
    if floor["assumptions_below_conservative_floor"]:
        raise ValueError("scenario_below_conservative_floor:"
                         + ",".join(floor["below_floor"]))
    return {
        "side": side,
        "quantity": format(filled.normalize(), "f"),
        "price": format(execution.normalize(), "f"),
        "fee": format(fee.normalize(), "f"),
        "reference_price": format(reference.normalize(), "f"),
        "working": True,
        "unfilled_quantity": format(unfilled.normalize(), "f"),
        "expected_cash_after": format(cash_after.normalize(), "f"),
        "expected_position_after": format(position_after.normalize(), "f"),
        "freshness_evaluated": book_age is not None and latency is not None,
        "calibration_status": CALIBRATION_STATUS,
        "live_execution": False,
        "live_trading_authorized": False,
        "broker_order_submitted": False,
    }
