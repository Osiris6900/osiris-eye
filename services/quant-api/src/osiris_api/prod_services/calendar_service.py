"""#386 Calendar next-open-day helper (weekend/holiday arithmetic).

Venue session/DST/halt verification needs licensed schedule data and lives
in exchange_calendar; this helper must not be read as schedule verification.

``next_open_day`` is the pure arithmetic primitive: the caller supplies the
holiday set, so an empty set means "no holidays supplied", never "the venue
has no holidays".  ``next_open_day_seeded`` is the HTTP-facing path: it reads
the sourced, versioned holiday calendar (``exchange_holiday_calendar``) and
fails closed for an unknown venue or a date outside seeded coverage instead
of assuming every weekday is open.
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..research_lab.calendar import is_open

# Venue-local "today" for the seeded venues. A venue without a known
# timezone is not guessed at: it is unavailable, like an unseeded venue.
_VENUE_TIMEZONES = {"XNYS": "America/New_York", "NSE": "Asia/Kolkata"}


def next_open_day(d: date, holidays: set, exchange: str) -> dict:
    if isinstance(d, datetime) or not isinstance(d, date):
        raise ValueError("date required")
    if not isinstance(exchange, str) or not exchange.strip():
        raise ValueError("exchange required")
    # Bounded like research_lab.next_business_day: a holiday set covering
    # every future weekday must fail closed, not pin a worker to date.max.
    n = d
    try:
        for _ in range(3660):
            n += timedelta(days=1)
            if is_open(n, holidays):
                break
        else:
            raise ValueError("no open day within search bound")
    except OverflowError as exc:  # date.max: fail closed, never crash
        raise ValueError("date out of range") from exc
    return {"next_open": n.isoformat(), "exchange": exchange.strip(),
            "days_skip": (n - d).days, "live_trading_authorized": False}


def venue_today(exchange: str) -> date:
    """Today in the venue's local timezone; unknown venues fail closed."""
    tz_name = _VENUE_TIMEZONES.get(
        exchange.strip().upper() if isinstance(exchange, str) else "")
    if tz_name is None:
        raise ValueError("exchange_calendar_unavailable")
    return datetime.now(ZoneInfo(tz_name)).date()


def next_open_day_seeded(d: date, exchange: str,
                         as_of: datetime | None = None) -> dict:
    """Next open day using the seeded holiday calendar, or fail closed.

    Raises ``ValueError("exchange_calendar_unavailable")`` for an unseeded
    venue and ``ValueError("exchange_calendar_out_of_range")`` when the
    search would leave seeded coverage (e.g. past the last seeded year):
    the answer is never extrapolated from weekends alone.
    """
    from ..exchange_holiday_calendar import (
        calendar, session_early_close, session_holiday_reason)

    if isinstance(d, datetime) or not isinstance(d, date):
        # A datetime compared against seeded date coverage raised
        # TypeError; reject it as invalid input instead.
        raise ValueError("date required")
    if not isinstance(exchange, str) or not exchange.strip():
        raise ValueError("exchange required")
    venue = exchange.strip().upper()
    loaded = calendar()
    body = loaded["venues"].get(venue)
    if body is None:
        raise ValueError("exchange_calendar_unavailable")
    if d < body["start"] or d >= body["end"]:
        raise ValueError("exchange_calendar_out_of_range")
    known_at = as_of or datetime.now(timezone.utc)
    if known_at.tzinfo is None or known_at.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    candidate = d + timedelta(days=1)
    while True:
        if candidate > body["end"]:
            raise ValueError("exchange_calendar_out_of_range")
        reason = session_holiday_reason(venue, candidate, known_at)
        if reason == "exchange_calendar_out_of_range":
            raise ValueError(reason)
        if reason is None and candidate.weekday() < 5:
            break
        candidate += timedelta(days=1)
    return {
        "next_open": candidate.isoformat(),
        "exchange": venue,
        "days_skip": (candidate - d).days,
        "early_close_local": session_early_close(venue, candidate, known_at),
        "holidays_source": "seeded_exchange_holiday_calendar",
        "calendar_sha256": loaded["sha256"],
        "coverage_start": body["start"].isoformat(),
        "coverage_end": body["end"].isoformat(),
        "live_calendar_feed": False,
        "live_trading_authorized": False,
    }
