"""#386 UTC business-day helpers (complements exchange_calendar).

Weekend/holiday arithmetic only; venue sessions, DST and halts are owned by
exchange_calendar / exchange_holiday_calendar with licensed schedule data.
"""
from datetime import date, timedelta


def _holidays(holidays) -> set:
    if holidays is None:
        return set()
    result = set(holidays)
    if any(not isinstance(h, date) for h in result):
        raise ValueError("holidays must be dates")
    return result


def is_open(d: date, holidays: set) -> bool:
    if not isinstance(d, date):
        raise ValueError("date required")
    return d.weekday() < 5 and d not in _holidays(holidays)


def next_business_day(d: date, holidays: set) -> date:
    holidays = _holidays(holidays)
    n = d + timedelta(days=1)
    while not is_open(n, holidays):
        n += timedelta(days=1)
    return n


def previous_business_day(d: date, holidays: set) -> date:
    holidays = _holidays(holidays)
    n = d - timedelta(days=1)
    while not is_open(n, holidays):
        n -= timedelta(days=1)
    return n


def business_days_between(start: date, end: date, holidays: set) -> int:
    """Open days in (start, end]; negative when end < start (antisymmetric)."""
    holidays = _holidays(holidays)
    if end < start:
        return -business_days_between(end, start, holidays)
    count, cursor = 0, start
    while cursor < end:
        cursor += timedelta(days=1)
        if is_open(cursor, holidays):
            count += 1
    return count
