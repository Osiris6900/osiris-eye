"""#386 UTC business-day helpers (complements exchange_calendar).

Weekend/holiday arithmetic only; venue sessions, DST and halts are owned by
exchange_calendar / exchange_holiday_calendar with licensed schedule data.

Exact ``date`` values only: a ``datetime`` holiday never equals a ``date``,
so accepting one would silently ignore the holiday (fail-open).
"""
from datetime import date, datetime, timedelta

_MAX_RANGE_DAYS = 146_097  # 400 years; the arithmetic below is per-day


def _exact_date(value, field="date") -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f"{field} required")
    return value


def _holidays(holidays) -> set:
    if holidays is None:
        return set()
    if isinstance(holidays, (str, bytes, dict)):
        raise ValueError("holidays must be dates")
    # Bounded materialisation: an unbounded/infinite iterable would pin
    # a worker; more holidays than the max range can never matter.
    result = set()
    try:
        for count, holiday in enumerate(holidays, 1):
            if count > _MAX_RANGE_DAYS:
                raise ValueError("too many holidays")
            result.add(holiday)
    except TypeError as exc:
        raise ValueError("holidays must be dates") from exc
    if any(isinstance(h, datetime) or not isinstance(h, date) for h in result):
        raise ValueError("holidays must be dates")
    return result


def _is_open_validated(d: date, holidays: set) -> bool:
    return d.weekday() < 5 and d not in holidays


def is_open(d: date, holidays: set) -> bool:
    # Validate once here; internal loops must use _is_open_validated with an
    # already-validated set. Re-validating per day made next/previous/
    # business_days_between O(days * holidays) -- a CPU blow-up an
    # authenticated caller could trigger with a large holiday set.
    return _is_open_validated(_exact_date(d), _holidays(holidays))


# A holiday set covering every future weekday must fail closed in bounded
# time instead of looping toward date.max (an authenticated caller could
# otherwise pin a worker). Ten years of consecutive closures is far beyond
# any real venue closure; beyond it the calendar data is not credible.
_MAX_SEARCH_DAYS = 3660


def next_business_day(d: date, holidays: set) -> date:
    holidays = _holidays(holidays)
    n = _exact_date(d)
    try:
        for _ in range(_MAX_SEARCH_DAYS):
            n += timedelta(days=1)
            if _is_open_validated(n, holidays):
                return n
    except OverflowError as exc:
        raise ValueError("date out of range") from exc
    raise ValueError("no open day within search bound (calendar not credible)")


def previous_business_day(d: date, holidays: set) -> date:
    holidays = _holidays(holidays)
    n = _exact_date(d)
    try:
        for _ in range(_MAX_SEARCH_DAYS):
            n -= timedelta(days=1)
            if _is_open_validated(n, holidays):
                return n
    except OverflowError as exc:
        raise ValueError("date out of range") from exc
    raise ValueError("no open day within search bound (calendar not credible)")


def business_days_between(start: date, end: date, holidays: set) -> int:
    """Open days in (start, end]; negative when end < start (antisymmetric)."""
    start, end = _exact_date(start, "start"), _exact_date(end, "end")
    holidays = _holidays(holidays)
    if abs((end - start).days) > _MAX_RANGE_DAYS:
        raise ValueError("date range too large")
    if end < start:
        return -business_days_between(end, start, holidays)
    count, cursor = 0, start
    while cursor < end:
        cursor += timedelta(days=1)
        if _is_open_validated(cursor, holidays):
            count += 1
    return count
