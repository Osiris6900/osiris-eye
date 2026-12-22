# Global Exchange Calendar Foundation

OSIRIS EYE now has a provider-neutral, versioned calendar store for all supported asset classes and venues. It supports IANA time zones, local session windows, overnight sessions, holidays, early closes/special sessions, and point-in-time versions.

## API

- `POST /market-data/calendars/sessions`: append a calendar record.
- `GET /market-data/calendars/sessions?venue=XNYS&calendar_date=2026-11-03&as_of=...`: read the latest version known as of a timestamp.
- `GET /market-data/calendars/status?venue=XNYS&at=2026-11-03T15:00:00Z&as_of=...`: evaluate whether the venue is in a configured session.

Example import:

```json
{
  "effective_at": "2026-01-01T00:00:00Z",
  "record": {
    "venue": "XNYS",
    "timezone": "America/New_York",
    "calendar_date": "2026-11-03",
    "is_holiday": false,
    "sessions": [{"open": "09:30", "close": "16:00"}],
    "source": "licensed-calendar-feed-or-operator"
  }
}
```

A close time less than or equal to its open time means the session closes on the following local date. Early closes are represented by that date's shorter session. Holidays have no sessions. Timestamps must include a timezone; local session times use the venue IANA timezone, with nonexistent DST wall times rejected.

## Persistence and trust boundaries

SQLite path is configurable with `OSIRIS_CALENDAR_DB_PATH`, defaulting to `data/osiris_exchange_calendar.sqlite3`. Records are append-only and unique per venue/date/effective timestamp. Deployments must mount persistent storage and back it up.

This is a calendar engine, not an official worldwide holiday database. Initial records must come from an operator or trusted/licensed source; provenance is retained. No global calendar vendor is bundled, no exchange connectivity is implied, and unknown dates return `calendar_data_unavailable` rather than being assumed open or closed. Live execution remains disabled.

## Halt windows and strictness (#386 slice, 2026-12-22)

A calendar-date record may carry `halt_windows`: half-open UTC intervals
(`{"start": ..., "end": ...}`, timezone-aware) during which the venue is
closed even inside a configured session. `GET .../status` then returns
`is_open: false`, `halted: true`, `reason: "market_halt"` with the halt
bounds and the underlying session bounds. Halt windows must intersect the
record's local day or the following day (overnight-session close); a halt
bound to another date is rejected rather than stored where status would
never evaluate it. Overlapping halts, naive timestamps, unknown record or
session fields (including typo'd `is_holliday` and spoofed trust flags),
equal open/close sessions, and non-`YYYY-MM-DD` dates are rejected.
Stored rows are re-validated on every read, so a corrupted or legacy row
(holiday carrying sessions, bad timezone, malformed session/halt JSON)
fails closed instead of reporting open. Every status response carries
`schedule_verified: false` and `live_trading_authorized: false`:
operator import alone never verifies a schedule. The seeded holiday
calendar (`exchange_holiday_calendar`) likewise validates its cited
sources strictly (HTTPS URLs, strict published dates, no duplicate JSON
keys, weekday holidays, valid venue timezones) and reports each venue's
timezone in its summary.

This does not close #386: licensed exchange schedule/holiday/DST/halt
verification per venue, coverage beyond the seeded XNYS (to 2026-12-31)
and NSE (2026) ranges, and independent verification remain external.
