"""Fail-closed simulation risk checks; no broker integration."""
import math
from contextvars import ContextVar
from dataclasses import dataclass

# Paper submission binds these. Direct check_execution calls stay closed only
# on the explicit kill-switch, freshness, and risk-service arguments.
_clock_healthy: ContextVar[bool] = ContextVar("osiris_paper_clock_healthy", default=True)
_timestamp_verdict: ContextVar[str | None] = ContextVar(
    "osiris_paper_timestamp_verdict", default=None,
)


def bind_paper_clock_gate(*, clock_healthy: bool, timestamp_verdict: str | None):
    """Fail closed for new orders when host time is degraded or an event is untrusted."""
    return (
        _clock_healthy.set(clock_healthy is True),
        _timestamp_verdict.set(timestamp_verdict),
    )


def reset_paper_clock_gate(tokens) -> None:
    _clock_healthy.reset(tokens[0])
    _timestamp_verdict.reset(tokens[1])


@dataclass(frozen=True)
class RiskLimits:
    max_order_notional: float = 10000.0
    max_position_notional: float = 50000.0
    max_daily_loss: float = 1000.0
    max_gross_exposure: float = 100000.0


def _is_finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def check_order(
    *,
    quantity: float,
    price: float,
    current_position_notional: float,
    daily_pnl: float,
    limits: RiskLimits = RiskLimits(),
) -> tuple[bool, str]:
    """Preserve the API reason strings while matching Rust decision semantics."""
    values = (quantity, price, current_position_notional, daily_pnl)
    if any(not _is_finite_number(value) for value in values):
        return False, "invalid_numeric_input"

    if (
        quantity <= 0
        or price <= 0
        or current_position_notional < 0
    ):
        return False, "invalid_order_or_position"

    limit_values = (
        limits.max_order_notional,
        limits.max_position_notional,
        limits.max_daily_loss,
    )
    if any(not _is_finite_number(value) for value in limit_values):
        return False, "invalid_risk_limits"
    if (
        limits.max_order_notional <= 0
        or limits.max_position_notional <= 0
        or limits.max_daily_loss < 0
    ):
        return False, "invalid_risk_limits"

    try:
        notional = float(quantity) * float(price)
        projected_position = float(current_position_notional) + notional
    except (OverflowError, ValueError):
        return False, "invalid_numeric_input"

    if not math.isfinite(notional) or not math.isfinite(projected_position):
        return False, "invalid_numeric_input"
    if notional > limits.max_order_notional:
        return False, "max_order_notional_exceeded"
    if projected_position > limits.max_position_notional:
        return False, "max_position_notional_exceeded"
    if daily_pnl <= -limits.max_daily_loss:
        return False, "daily_loss_limit_reached"
    return True, "approved_for_simulation_only"


def pretrade_gate(
    *,
    kill_switch_active: object = True,
    market_data_fresh: object = False,
    risk_service_available: object = False,
) -> tuple[bool, str]:
    """Fail closed unless risk is reachable, the kill switch is off, and the feed is fresh.

    Defaults are closed. Approval is not possible from this gate, and it does not
    route orders. A degraded host clock or an untrusted event time, when the
    paper path has bound one, is closed before the other checks.
    """
    if _clock_healthy.get() is not True:
        return False, "clock_degraded"
    if _timestamp_verdict.get() == "timestamp_untrusted":
        return False, "timestamp_untrusted"
    if risk_service_available is not True:
        return False, "risk_service_unavailable"
    if kill_switch_active is not False:
        return False, "kill_switch_active"
    if market_data_fresh is not True:
        return False, "stale_market_data"
    return True, "pretrade_clear"


def check_execution(
    *,
    side: object,
    quantity: float,
    price: float,
    current_position_notional: float,
    current_gross_exposure: float,
    daily_pnl: float,
    limits: RiskLimits = RiskLimits(),
    kill_switch_active: object = True,
    market_data_fresh: object = False,
    risk_service_available: object = False,
    symbol: object = None,
    as_of: object = None,
) -> tuple[bool, str, bool]:
    """Paper-only execution gate. Never authorizes a live broker order.

    Returns ``(approved, reason, limits_evaluated)``. Kill-switch, stale-feed,
    and risk-service checks run before notional limits, so a tripped gate does
    not count as a risk approval.
    """
    clear, gate = pretrade_gate(
        kill_switch_active=kill_switch_active,
        market_data_fresh=market_data_fresh,
        risk_service_available=risk_service_available,
    )
    if not clear:
        return False, gate, False
    if symbol is not None:
        # Imported here so the numeric gate can stay importable without the catalog.
        from .instrument_master import assess_order

        decision = assess_order(
            symbol, price=price, quantity=quantity,
            as_of=as_of if isinstance(as_of, str) else None,
        )
        if not decision["ok"]:
            return False, decision["reason"], False

    if any(
        not _is_finite_number(value)
        for value in (
            quantity, price, current_position_notional, current_gross_exposure, daily_pnl,
        )
    ):
        return False, "invalid_numeric_input", True
    limit_values = (
        limits.max_order_notional, limits.max_position_notional,
        limits.max_daily_loss, limits.max_gross_exposure,
    )
    if any(not _is_finite_number(value) for value in limit_values):
        return False, "invalid_risk_limits", True
    if (
        limits.max_order_notional <= 0
        or limits.max_position_notional <= 0
        or limits.max_daily_loss < 0
        or limits.max_gross_exposure <= 0
    ):
        return False, "invalid_risk_limits", True
    if (
        float(quantity) <= 0
        or float(price) <= 0
        or float(current_position_notional) < 0
        or float(current_gross_exposure) < 0
    ):
        return False, "invalid_order_or_position", True
    if not isinstance(side, str) or side.upper() not in ("BUY", "SELL"):
        return False, "invalid_order_or_position", True

    try:
        notional = float(quantity) * float(price)
    except (OverflowError, ValueError):
        return False, "invalid_numeric_input", True
    if not math.isfinite(notional):
        return False, "invalid_numeric_input", True
    if notional > limits.max_order_notional:
        return False, "max_order_notional_exceeded", True

    if side.upper() == "BUY":
        approved, reason = check_order(
            quantity=quantity,
            price=price,
            current_position_notional=current_position_notional,
            daily_pnl=daily_pnl,
            limits=limits,
        )
        if not approved:
            return False, reason, True
        if float(current_gross_exposure) < float(current_position_notional):
            # Gross exposure includes this position; a smaller gross figure
            # is inconsistent input that would bypass the gross cap. Checked
            # after the specific order/position/daily-loss limits so those
            # rejection reasons stay precise, but before any approval.
            return False, "invalid_order_or_position", True
        projected_gross = float(current_gross_exposure) + notional
        if not math.isfinite(projected_gross):
            return False, "invalid_numeric_input", True
        if projected_gross > limits.max_gross_exposure:
            return False, "exposure_budget_exceeded", True
        return True, "approved_for_simulation_only", True

    if notional > float(current_position_notional) or notional > float(current_gross_exposure):
        return False, "invalid_order_or_position", True
    if float(current_gross_exposure) < float(current_position_notional):
        # Same gross/position consistency rule as the BUY path: never
        # approve against an exposure figure smaller than the position.
        return False, "invalid_order_or_position", True
    return True, "approved_for_simulation_only", True
