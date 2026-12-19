"""#386 UTC business-day helpers (complements exchange_calendar)."""
from datetime import date, timedelta
def next_business_day(d: date, holidays: set) -> date:
    n = d + timedelta(days=1)
    while n.weekday() >= 5 or n in holidays: n += timedelta(days=1)
    return n
def is_open(d: date, holidays: set) -> bool: return d.weekday() < 5 and d not in holidays
