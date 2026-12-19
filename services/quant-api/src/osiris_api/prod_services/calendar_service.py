"""#386 Production calendar with holiday validation."""
from datetime import date, timedelta
def next_open_day(d: date, holidays: set, exchange: str) -> dict:
    n = d + timedelta(days=1)
    while n.weekday() >= 5 or n in holidays: n += timedelta(days=1)
    return {"next_open": n.isoformat(), "exchange": exchange, "days_skip": (n-d).days}
