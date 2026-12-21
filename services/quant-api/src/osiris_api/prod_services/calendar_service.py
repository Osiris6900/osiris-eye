"""#386 Calendar next-open-day helper (weekend/holiday arithmetic).

Venue session/DST/halt verification needs licensed schedule data and lives
in exchange_calendar; this helper must not be read as schedule verification.
"""
from datetime import date, timedelta

from ..research_lab.calendar import is_open


def next_open_day(d: date, holidays: set, exchange: str) -> dict:
    if not isinstance(d, date):
        raise ValueError("date required")
    if not isinstance(exchange, str) or not exchange.strip():
        raise ValueError("exchange required")
    n = d + timedelta(days=1)
    while not is_open(n, holidays):
        n += timedelta(days=1)
    return {"next_open": n.isoformat(), "exchange": exchange,
            "days_skip": (n - d).days, "live_trading_authorized": False}
