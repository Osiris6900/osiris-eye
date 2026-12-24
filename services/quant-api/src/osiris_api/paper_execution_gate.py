"""Fail-closed paper-order authorization across feed, model and risk boundaries.

This module does not connect to brokers or place orders.
"""
from dataclasses import dataclass
from datetime import datetime, timezone

from .paper_kill_switch import paper_kill_switch_explicitly_engaged
from .risk import RiskLimits, check_execution


@dataclass(frozen=True)
class PaperOrderContext:
    quantity: float
    price: float
    current_position_notional: float
    daily_pnl: float
    observation_time_ms: int
    decision_time_ms: int
    model_approved: bool
    feed_authenticated: bool
    feed_entitled: bool
    kill_switch_active: bool
    max_feed_age_ms: int = 5000
    symbol: str | None = None
    current_gross_exposure: float | None = None


# 9999-12-31T23:59:59.999Z: the largest instant a datetime can name.
_MAX_TIME_MS = 253402300799000
# One day, matching paper_execution_realism's ms cap: an unbounded age
# budget let a caller declare any stale feed fresh.
_MAX_FEED_AGE_MS = 86_400_000


def _as_of(decision_time_ms: int) -> str | None:
    """Decision instant for the instrument session. An unusable clock is omitted."""
    if decision_time_ms > _MAX_TIME_MS:
        return None
    try:
        return datetime.fromtimestamp(decision_time_ms / 1000, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def authorize_paper_order(
    context: PaperOrderContext, limits: RiskLimits = RiskLimits()
) -> tuple[bool, str]:
    """Authorize simulation only after all independent gates pass.

    An explicitly engaged operator kill switch
    (``OSIRIS_PAPER_KILL_SWITCH``) blocks authorization even when the
    caller-supplied context claims it is off; unset preserves the
    legacy context reading.
    """
    if context.kill_switch_active is not False or paper_kill_switch_explicitly_engaged():
        return False, "kill_switch_active"
    if context.feed_authenticated is not True:
        return False, "feed_unauthenticated"
    if context.feed_entitled is not True:
        return False, "feed_unentitled"
    if context.model_approved is not True:
        return False, "model_not_approved"
    if (
        isinstance(context.observation_time_ms, bool)
        or isinstance(context.decision_time_ms, bool)
        or isinstance(context.max_feed_age_ms, bool)
        or not all(
            isinstance(v, int)
            for v in (
                context.observation_time_ms,
                context.decision_time_ms,
                context.max_feed_age_ms,
            )
        )
        or context.observation_time_ms < 0
        or context.decision_time_ms < 0
        or context.max_feed_age_ms < 0
        or context.max_feed_age_ms > _MAX_FEED_AGE_MS
        # Beyond the largest nameable instant _as_of() omits the session
        # clock, and a 24/7 instrument then authorized on an absurd
        # (e.g. year-33658) feed timestamp instead of failing closed.
        or context.observation_time_ms > _MAX_TIME_MS
        or context.decision_time_ms > _MAX_TIME_MS
    ):
        return False, "invalid_feed_timestamp"
    age = context.decision_time_ms - context.observation_time_ms
    if age < 0:
        return False, "future_observation"
    if age > context.max_feed_age_ms:
        return False, "stale_feed"
    symbol = context.symbol
    if not isinstance(symbol, str) or not symbol.strip():
        return False, "unknown_instrument"
    # The paper gate names an instrument. A missing or inactive one cannot pass.
    from .instrument_master import assess_order

    decision = assess_order(
        symbol, price=context.price, quantity=context.quantity,
        as_of=_as_of(context.decision_time_ms),
    )
    if not decision["ok"]:
        return False, decision["reason"]
    if context.current_gross_exposure is None:
        return False, "exposure_input_missing"
    # This gate has no side. Project the order as a buy, which adds gross.
    approved, reason, _evaluated = check_execution(
        side="BUY",
        quantity=context.quantity,
        price=context.price,
        current_position_notional=context.current_position_notional,
        current_gross_exposure=context.current_gross_exposure,
        daily_pnl=context.daily_pnl,
        limits=limits,
        kill_switch_active=False,
        market_data_fresh=True,
        risk_service_available=True,
    )
    return approved, reason
