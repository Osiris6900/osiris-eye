"""Versioned, provider-neutral exchange session calendar.

Calendar data is supplied by an operator or a trusted upstream source; this module
validates and stores it but does not claim official global holiday coverage.
Operator-supplied records are never labelled schedule-verified: status always
reports ``schedule_verified=False`` and ``live_trading_authorized=False``.
Venue halt windows are half-open UTC intervals on a calendar-date record
(#386); an instant inside a halt is closed even inside a configured session.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def aware_utc(value: str | None) -> datetime:
    raw = datetime.now(timezone.utc).isoformat() if value is None else value
    if not isinstance(raw, str) or not raw:
        raise ValueError("timestamp_must_be_timezone_aware_iso8601")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("timestamp_must_be_timezone_aware_iso8601") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp_must_be_timezone_aware_iso8601")
    return parsed.astimezone(timezone.utc)


_VENUE_RE = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,63}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_RECORD_FIELDS = {"venue", "timezone", "calendar_date", "is_holiday",
                  "sessions", "source", "halt_windows"}


def _venue(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid_venue")
    venue = value.strip().upper()
    if not _VENUE_RE.fullmatch(venue):
        raise ValueError("invalid_venue")
    return venue


def _calendar_date(value: Any) -> date:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise ValueError("calendar_date_must_be_yyyy_mm_dd")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("calendar_date_must_be_yyyy_mm_dd") from exc


def _halt_windows(value: Any, day: date, zone: ZoneInfo) -> list[dict[str, str]]:
    """Half-open UTC halt intervals bound to this calendar date.

    A halt that cannot intersect the local day (or the following day, which
    an overnight session closes into) would never be evaluated by status()
    for the date it was meant for, so it is rejected instead of stored as a
    silently ineffective halt.
    """
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("invalid_halt_window")
    try:
        window_start = _local_datetime(day, time(0, 0), zone).astimezone(timezone.utc)
        window_end = _local_datetime(day + timedelta(days=2), time(0, 0),
                                     zone).astimezone(timezone.utc)
    except (OverflowError, ValueError):
        # Local midnight itself is DST-ambiguous/nonexistent in a few zones;
        # fall back to a UTC-day bound rather than rejecting every halt.
        try:
            window_start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - timedelta(days=1)
            window_end = window_start + timedelta(days=4)
        except OverflowError as exc:
            raise ValueError("calendar_date_out_of_range") from exc
    parsed = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"start", "end"}:
            raise ValueError("invalid_halt_window")
        try:
            start, end = aware_utc(item["start"]), aware_utc(item["end"])
        except ValueError as exc:
            raise ValueError("invalid_halt_window") from exc
        if end <= start or end <= window_start or start >= window_end:
            raise ValueError("invalid_halt_window")
        parsed.append((start, end))
    parsed.sort()
    for left, right in zip(parsed, parsed[1:]):
        if right[0] < left[1]:
            raise ValueError("overlapping_halt_windows")
    return [{"start": start.isoformat(), "end": end.isoformat()}
            for start, end in parsed]


def _local_datetime(day: date, clock: time, zone: ZoneInfo) -> datetime:
    if clock.tzinfo is not None:
        raise ValueError("session_times_must_be_local_wall_times")
    candidate = datetime.combine(day, clock).replace(tzinfo=zone)
    # Reject nonexistent local times (DST spring-forward gaps).
    try:
        roundtrip = candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
    except OverflowError as exc:  # 9999-12-31 local evening -> UTC overflow
        raise ValueError("calendar_date_out_of_range") from exc
    if roundtrip != candidate.replace(tzinfo=None):
        raise ValueError("session_time_is_nonexistent_due_to_dst")
    if candidate.utcoffset() != candidate.replace(fold=1).utcoffset():
        raise ValueError("session_time_is_ambiguous_due_to_dst")
    return candidate


def normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError("calendar_record_must_be_object")
    if set(record) - _RECORD_FIELDS:
        # A typo such as "is_holliday" must fail closed, not silently turn a
        # holiday record into an ordinary open day. Spoofed trust flags
        # ("verified", "live_trading_authorized") are likewise rejected.
        raise ValueError("unknown_calendar_field")
    venue = _venue(record.get("venue"))
    tz_name = record.get("timezone")
    source = record.get("source", "operator")
    if not isinstance(source, str) or not source.strip() or len(source) > 200 \
            or any(ord(c) < 32 or ord(c) == 127 for c in source):
        raise ValueError("invalid_source")
    if not isinstance(tz_name, str) or not tz_name.strip() \
            or tz_name != tz_name.strip():
        raise ValueError("invalid_iana_timezone")
    try:
        zone = ZoneInfo(tz_name)
    except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("invalid_iana_timezone") from exc
    day = _calendar_date(record.get("calendar_date"))
    holiday = record.get("is_holiday", False)
    sessions = record.get("sessions", [])
    if not isinstance(holiday, bool) or not isinstance(sessions, list) or len(sessions) > 20:
        raise ValueError("invalid_holiday_or_sessions")
    if holiday and sessions:
        raise ValueError("holiday_cannot_contain_sessions")
    normalized = []
    intervals = []
    for item in sessions:
        if not isinstance(item, dict) or set(item) != {"open", "close"}:
            raise ValueError("session_must_be_object")
        try:
            start = time.fromisoformat(item.get("open", ""))
            end = time.fromisoformat(item.get("close", ""))
        except (TypeError, ValueError) as exc:
            raise ValueError("session_open_close_must_be_hh_mm") from exc
        if start.tzinfo is not None or end.tzinfo is not None:
            raise ValueError("session_times_must_be_local_wall_times")
        if start.second or start.microsecond or end.second or end.microsecond:
            raise ValueError("session_times_must_use_minute_precision")
        if end == start:
            # Equal open/close is not a 24-hour session; it is ambiguous.
            raise ValueError("session_close_must_follow_open")
        start_local = _local_datetime(day, start, zone)
        try:
            end_day = day + timedelta(days=1) if end < start else day
        except OverflowError as exc:  # 9999-12-31 overnight: fail closed
            raise ValueError("calendar_date_out_of_range") from exc
        end_local = _local_datetime(end_day, end, zone)
        start_utc, end_utc = start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)
        if end_utc <= start_utc:
            raise ValueError("session_close_must_follow_open")
        intervals.append((start_utc, end_utc))
        normalized.append({"open": start.isoformat(timespec="minutes"),
                           "close": end.isoformat(timespec="minutes")})
    intervals.sort()
    for left, right in zip(intervals, intervals[1:]):
        if right[0] < left[1]:
            raise ValueError("overlapping_sessions")
    return {"venue": venue, "timezone": tz_name,
            "calendar_date": day.isoformat(), "is_holiday": holiday,
            "sessions": normalized, "source": source.strip(),
            "halt_windows": _halt_windows(record.get("halt_windows"), day, zone)}


class ExchangeCalendarStore:
    def __init__(self, database_path: str | None = None):
        self.database_path = database_path or os.getenv(
            "OSIRIS_CALENDAR_DB_PATH", "data/osiris_exchange_calendar.sqlite3")
        self._memory_anchor = None
        self._connection_path = self.database_path
        if self.database_path == ":memory:":
            # Each operation owns its connection; retain an isolated shared-memory
            # database for the lifetime of this store instead of losing its schema.
            self._connection_path = f"file:osiris-calendar-{uuid.uuid4().hex}?mode=memory&cache=shared"
            self._memory_anchor = sqlite3.connect(self._connection_path, uri=True)
        if self.database_path != ":memory:":
            Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS calendar_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                venue TEXT NOT NULL, calendar_date TEXT NOT NULL,
                effective_at TEXT NOT NULL, recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                timezone TEXT NOT NULL, is_holiday INTEGER NOT NULL,
                sessions_json TEXT NOT NULL, source TEXT NOT NULL,
                halt_windows_json TEXT NOT NULL DEFAULT '[]',
                UNIQUE(venue, calendar_date, effective_at))""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(calendar_versions)")}
            if "halt_windows_json" not in columns:
                db.execute("ALTER TABLE calendar_versions ADD COLUMN "
                           "halt_windows_json TEXT NOT NULL DEFAULT '[]'")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_calendar_asof
                ON calendar_versions(venue, calendar_date, effective_at DESC)""")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self._connection_path, timeout=10,
                             uri=self.database_path == ":memory:")
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def put(self, record: dict[str, Any], effective_at: str | None = None) -> dict[str, Any]:
        item = normalize_record(record)
        effective = aware_utc(effective_at).isoformat()
        with self._connect() as db:
            try:
                db.execute("""INSERT INTO calendar_versions
                    (venue, calendar_date, effective_at, timezone, is_holiday,
                     sessions_json, source, halt_windows_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (item["venue"], item["calendar_date"], effective, item["timezone"],
                     int(item["is_holiday"]), json.dumps(item["sessions"], separators=(",", ":")),
                     item["source"],
                     json.dumps(item["halt_windows"], separators=(",", ":"))))
            except sqlite3.IntegrityError as exc:
                raise ValueError("calendar_version_already_exists") from exc
        return {**item, "effective_at": effective, "stored": True}

    def get(self, venue: str, day: str, as_of: str | None = None) -> dict[str, Any] | None:
        venue = _venue(venue)
        parsed_day = _calendar_date(day).isoformat()
        cutoff = aware_utc(as_of).isoformat()
        with self._connect() as db:
            row = db.execute("""SELECT * FROM calendar_versions
                WHERE venue=? AND calendar_date=? AND effective_at<=?
                ORDER BY effective_at DESC, id DESC LIMIT 1""",
                (venue, parsed_day, cutoff)).fetchone()
        if not row:
            return None
        # Stored rows are re-validated on every read: a corrupted or legacy
        # row (holiday carrying sessions, bad timezone, malformed session or
        # halt shapes) must fail closed with ValueError, never report open
        # and never crash callers with KeyError/TypeError/ZoneInfo errors.
        if row["is_holiday"] not in (0, 1):
            raise ValueError("calendar_record_corrupt")
        try:
            sessions = json.loads(row["sessions_json"])
            halts = json.loads(row["halt_windows_json"] or "[]")
        except (TypeError, ValueError) as exc:
            raise ValueError("calendar_record_corrupt") from exc
        item = normalize_record({
            "venue": row["venue"], "timezone": row["timezone"],
            "calendar_date": row["calendar_date"],
            "is_holiday": bool(row["is_holiday"]), "sessions": sessions,
            "source": row["source"], "halt_windows": halts})
        if item["venue"] != venue or item["calendar_date"] != parsed_day:
            raise ValueError("calendar_record_corrupt")
        return {**item, "effective_at": row["effective_at"],
                "recorded_at": row["recorded_at"]}

    def status(self, venue: str, at: str, as_of: str | None = None) -> dict[str, Any]:
        instant = aware_utc(at)
        venue = _venue(venue)
        cutoff = aware_utc(as_of).isoformat()
        calendar_available = False
        current_item = None
        candidates = []
        halts = []
        # A venue can be up to fourteen hours ahead of UTC or twelve behind.
        # Its previous local session date can therefore be two UTC dates back.
        # Resolve each version's timezone before deciding which dates apply.
        for offset in (-2, -1, 0, 1):
            try:
                probe = (instant + timedelta(days=offset)).date().isoformat()
            except OverflowError:
                continue  # year 0001/9999 edge: closed, never a crash
            item = self.get(venue, probe, cutoff)
            if item:
                zone = ZoneInfo(item["timezone"])
                local_day = date.fromisoformat(item["calendar_date"])
                current_day = instant.astimezone(zone).date()
                if local_day == current_day:
                    calendar_available = True
                    current_item = item
                elif local_day != current_day - timedelta(days=1):
                    continue
                for window in item["halt_windows"]:
                    start = aware_utc(window["start"])
                    end = aware_utc(window["end"])
                    if start <= instant < end:
                        halts.append((start, end, item))
                for session in item["sessions"]:
                    open_time = time.fromisoformat(session["open"])
                    close_time = time.fromisoformat(session["close"])
                    start = _local_datetime(local_day, open_time, zone)
                    try:
                        end_day = local_day + timedelta(days=1) if close_time < open_time else local_day
                    except OverflowError:
                        continue
                    end = _local_datetime(end_day, close_time, zone)
                    start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
                    if start_utc <= instant < end_utc:
                        candidates.append((start_utc, end_utc, item))
        base = {"venue": venue, "at": instant.isoformat(),
                "schedule_verified": False, "live_trading_authorized": False}
        if candidates:
            # Overlapping sessions from adjacent calendar dates (overnight +
            # next-day) resolve deterministically to the latest-opening,
            # then earliest-closing session, never to probe order.
            latest_open = max(c[0] for c in candidates)
            start, end, item = min(
                (c for c in candidates if c[0] == latest_open),
                key=lambda c: c[1])
            common = {**base, "session_open": start.isoformat(),
                      "session_close": end.isoformat(),
                      "timezone": item["timezone"],
                      "calendar_source": item["source"],
                      "calendar_data_available": True,
                      "is_holiday": False}
            if halts:
                halt_start, halt_end, _ = sorted(halts)[0]
                return {**common, "is_open": False, "halted": True,
                        "reason": "market_halt",
                        "halt_start": halt_start.isoformat(),
                        "halt_end": halt_end.isoformat()}
            return {**common, "is_open": True, "halted": False}
        result = {**base, "is_open": False, "halted": bool(halts),
                  "calendar_data_available": calendar_available,
                  "reason": "outside_configured_sessions" if calendar_available
                  else "calendar_data_unavailable"}
        if current_item is not None:
            result.update({"timezone": current_item["timezone"],
                           "calendar_source": current_item["source"],
                           "is_holiday": current_item["is_holiday"]})
        if halts:
            halt_start, halt_end, _ = sorted(halts)[0]
            result.update({"halt_start": halt_start.isoformat(),
                           "halt_end": halt_end.isoformat()})
        return result
