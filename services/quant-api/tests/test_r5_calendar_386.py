"""#386 regression tests: halt windows, strict schema, corrupt-row fail-closed."""
from datetime import date, datetime, timezone

import pytest

from osiris_api.exchange_calendar import ExchangeCalendarStore, normalize_record
from osiris_api.exchange_holiday_calendar import (
    session_early_close, session_holiday_reason, summary)
from osiris_api.research_lab import calendar as cal


def record(**overrides):
    item = {"venue": "XNYS", "timezone": "America/New_York",
            "calendar_date": "2026-11-03",
            "sessions": [{"open": "09:30", "close": "16:00"}],
            "source": "test-fixture"}
    item.update(overrides)
    return item


HALT = [{"start": "2026-11-03T15:00:00Z", "end": "2026-11-03T16:00:00Z"}]


def test_venue_halt_closes_an_otherwise_open_session():
    store = ExchangeCalendarStore(":memory:")
    stored = store.put(record(halt_windows=HALT), "2026-01-01T00:00:00Z")
    assert stored["halt_windows"][0]["start"].startswith("2026-11-03T15:00")
    assert store.get("XNYS", "2026-11-03")["halt_windows"] == stored["halt_windows"]
    before = store.status("XNYS", "2026-11-03T14:59:59Z")
    assert before["is_open"] is True and before["halted"] is False
    assert before["schedule_verified"] is False
    assert before["live_trading_authorized"] is False
    during = store.status("XNYS", "2026-11-03T15:30:00Z")
    assert during["is_open"] is False and during["halted"] is True
    assert during["reason"] == "market_halt"
    assert during["session_close"] == "2026-11-03T21:00:00+00:00"
    # Half-open: the halt end instant itself is open again.
    assert store.status("XNYS", "2026-11-03T16:00:00Z")["is_open"] is True


def test_halt_windows_validated_fail_closed():
    with pytest.raises(ValueError, match="invalid_halt_window"):
        normalize_record(record(halt_windows=[{"start": "2026-11-03T15:00:00",
                                               "end": "2026-11-03T16:00:00Z"}]))
    with pytest.raises(ValueError, match="invalid_halt_window"):
        normalize_record(record(halt_windows=[{"start": HALT[0]["end"],
                                               "end": HALT[0]["start"]}]))
    with pytest.raises(ValueError, match="overlapping_halt_windows"):
        normalize_record(record(halt_windows=HALT + [
            {"start": "2026-11-03T15:30:00Z", "end": "2026-11-03T17:00:00Z"}]))
    # A halt bound to a different date would never be evaluated: reject it.
    with pytest.raises(ValueError, match="invalid_halt_window"):
        normalize_record(record(halt_windows=[
            {"start": "2026-12-25T15:00:00Z", "end": "2026-12-25T16:00:00Z"}]))
    with pytest.raises(ValueError, match="invalid_halt_window"):
        normalize_record(record(halt_windows=[{"start": HALT[0]["start"],
                                               "end": HALT[0]["end"],
                                               "verified": True}]))


def test_unknown_fields_and_zero_length_session_rejected():
    with pytest.raises(ValueError, match="unknown_calendar_field"):
        normalize_record(record(is_holliday=True, sessions=[]))
    with pytest.raises(ValueError, match="unknown_calendar_field"):
        normalize_record(record(verified=True))
    with pytest.raises(ValueError, match="unknown_calendar_field"):
        normalize_record(record(live_trading_authorized=True))
    with pytest.raises(ValueError, match="session_must_be_object"):
        normalize_record(record(sessions=[{"open": "09:30", "close": "16:00",
                                           "halt": False}]))
    with pytest.raises(ValueError, match="session_close_must_follow_open"):
        normalize_record(record(sessions=[{"open": "09:30", "close": "09:30"}]))
    with pytest.raises(ValueError, match="invalid_venue"):
        normalize_record(record(venue="XNYS evil/../"))
    with pytest.raises(ValueError, match="calendar_date_must_be"):
        normalize_record(record(calendar_date="20261103"))


@pytest.mark.parametrize("sql", [
    "UPDATE calendar_versions SET is_holiday=1",
    "UPDATE calendar_versions SET timezone='Mars/Olympus'",
    "UPDATE calendar_versions SET sessions_json='{\"open\":\"09:30\"}'",
    "UPDATE calendar_versions SET sessions_json='[{\"open\":\"09:30\"}]'",
    "UPDATE calendar_versions SET sessions_json='[{\"open\":930,\"close\":\"16:00\"}]'",
    "UPDATE calendar_versions SET halt_windows_json='[{\"start\":\"x\",\"end\":\"y\"}]'",
    "UPDATE calendar_versions SET is_holiday=2",
])
def test_corrupt_stored_row_fails_closed_with_value_error(sql):
    store = ExchangeCalendarStore(":memory:")
    store.put(record(), "2026-01-01T00:00:00Z")
    with store._connect() as db:
        db.execute(sql)
    with pytest.raises(ValueError):
        store.status("XNYS", "2026-11-03T15:00:00Z")
    with pytest.raises(ValueError):
        store.get("XNYS", "2026-11-03")


def test_venue_type_and_closed_status_provenance():
    store = ExchangeCalendarStore(":memory:")
    store.put(record(is_holiday=True, sessions=[]), "2026-01-01T00:00:00Z")
    for bad in (None, 123, "", "XN YS"):
        with pytest.raises(ValueError, match="invalid_venue"):
            store.status(bad, "2026-11-03T15:00:00Z")
        with pytest.raises(ValueError, match="invalid_venue"):
            store.get(bad, "2026-11-03")
    closed = store.status("XNYS", "2026-11-03T15:00:00Z")
    assert closed["is_open"] is False and closed["is_holiday"] is True
    assert closed["calendar_source"] == "test-fixture"
    assert closed["schedule_verified"] is False
    assert closed["live_trading_authorized"] is False
    unknown = store.status("XNAS", "2026-11-03T15:00:00Z")
    assert unknown["calendar_data_available"] is False
    assert unknown["schedule_verified"] is False


def test_overlapping_adjacent_date_sessions_resolve_deterministically():
    store = ExchangeCalendarStore(":memory:")
    store.put(record(calendar_date="2026-11-02",
                     sessions=[{"open": "18:00", "close": "17:00"}]),
              "2026-01-01T00:00:00Z")
    store.put(record(), "2026-01-01T00:00:00Z")
    # 15:00Z is inside both the overnight session and today's cash session;
    # the latest-opening (today's) session wins regardless of probe order.
    result = store.status("XNYS", "2026-11-03T15:00:00Z")
    assert result["is_open"] is True
    assert result["session_open"] == "2026-11-03T14:30:00+00:00"
    assert result["session_close"] == "2026-11-03T21:00:00+00:00"


def test_legacy_database_without_halt_column_is_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "legacy.sqlite"
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE calendar_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, venue TEXT NOT NULL,
        calendar_date TEXT NOT NULL, effective_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        timezone TEXT NOT NULL, is_holiday INTEGER NOT NULL,
        sessions_json TEXT NOT NULL, source TEXT NOT NULL,
        UNIQUE(venue, calendar_date, effective_at))""")
    db.execute("INSERT INTO calendar_versions (venue, calendar_date,"
               " effective_at, timezone, is_holiday, sessions_json, source)"
               " VALUES ('XNYS','2026-11-03','2026-01-01T00:00:00+00:00',"
               " 'America/New_York',0,'[{\"open\":\"09:30\",\"close\":\"16:00\"}]',"
               " 'legacy')")
    db.commit(); db.close()
    store = ExchangeCalendarStore(str(path))
    assert store.status("XNYS", "2026-11-03T15:00:00Z")["is_open"] is True
    store.put(record(calendar_date="2026-11-04", halt_windows=[
        {"start": "2026-11-04T15:00:00Z", "end": "2026-11-04T16:00:00Z"}]),
        "2026-01-01T00:00:00Z")
    assert store.status("XNYS", "2026-11-04T15:30:00Z")["reason"] == "market_halt"


def test_business_day_helpers_reject_datetime_holidays():
    with pytest.raises(ValueError):
        cal.is_open(date(2026, 12, 25), {datetime(2026, 12, 25)})
    with pytest.raises(ValueError):
        cal.next_business_day(datetime(2026, 12, 24, 15), {date(2026, 12, 25)})
    with pytest.raises(ValueError):
        cal.is_open(date(2026, 12, 25), "2026-12-25")
    assert cal.next_business_day(date(2026, 12, 24), {date(2026, 12, 25)}) == date(2026, 12, 28)
    with pytest.raises(ValueError, match="out of range"):
        cal.next_business_day(date(9999, 12, 31), set())
    with pytest.raises(ValueError, match="too large"):
        cal.business_days_between(date(1, 1, 1), date(9999, 12, 31), set())


def test_seeded_calendar_datetime_local_day_and_summary():
    as_of = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert session_holiday_reason("XNYS", datetime(2026, 12, 25), as_of) == "exchange_holiday"
    assert session_holiday_reason("XNYS", "2026-12-25", as_of) == "exchange_calendar_unavailable"
    assert session_holiday_reason("XNYS", date(2026, 12, 25), date(2026, 12, 1)) == "exchange_calendar_unavailable"
    assert session_early_close("XNYS", datetime(2026, 11, 27), as_of) == "13:00"
    body = summary()
    assert body["bse_seeded"] is False
    assert body["live_trading_authorized"] is False
    zones = {row["venue"]: row["timezone"] for row in body["venues"]}
    assert zones == {"NSE": "Asia/Kolkata", "XNYS": "America/New_York"}


def test_calendar_route_envelope_is_strict():
    from fastapi import HTTPException
    from osiris_api.calendar_routes import import_calendar_record
    for payload in ({"record": record(), "effective-at": "2026-01-01T00:00:00Z"},
                    {"record": record(), "verified": True},
                    {"effective_at": "2026-01-01T00:00:00Z"},
                    {"record": "XNYS"}):
        with pytest.raises(HTTPException) as exc:
            import_calendar_record(payload)
        assert exc.value.status_code == 422


def test_business_days_large_holiday_set_not_quadratic():
    from datetime import timedelta

    class CountingHolidays:
        def __init__(self, days):
            self.days = days
            self.iterations = 0

        def __iter__(self):
            self.iterations += 1
            return iter(self.days)

    holidays = CountingHolidays(
        [date(2026, 1, 1) + timedelta(days=i) for i in range(0, 730, 7)])
    result = cal.business_days_between(
        date(2026, 1, 1), date(2027, 12, 31), holidays)
    assert isinstance(result, int)
    assert holidays.iterations == 1
    holidays2 = CountingHolidays([date(2026, 1, 5)])
    assert cal.next_business_day(date(2026, 1, 2), holidays2) == date(2026, 1, 6)
    assert holidays2.iterations == 1
