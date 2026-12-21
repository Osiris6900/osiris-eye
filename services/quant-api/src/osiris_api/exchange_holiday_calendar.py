"""Sourced, versioned holiday and early closes for instrument-master venues.

A date inside a venue's seeded coverage is closed only when a cited source
was already published. A date outside that coverage fails closed. This is not
a live circular feed. An early close shortens the session; it is not a
full-day holiday.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_VENUE_RE = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,63}")


def _invalid():
    raise ValueError("invalid_exchange_holiday_calendar")


def _strict_date(value: object) -> date:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        _invalid()
    try:
        return date.fromisoformat(value)  # type: ignore[arg-type]
    except ValueError:
        _invalid()


def _no_duplicate_keys(pairs):
    # json.loads otherwise keeps the last duplicate key silently, which
    # would let a second venue/source definition shadow the cited one.
    result = {}
    for key, value in pairs:
        if key in result:
            _invalid()
        result[key] = value
    return result


def _load() -> dict[str, Any]:
    path = Path(__file__).with_name("exchange_holiday_calendar.json")
    raw = path.read_bytes()
    try:
        payload = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
    except ValueError as exc:
        raise ValueError("invalid_exchange_holiday_calendar") from exc
    if not isinstance(payload, dict) or payload.get("schema") != "osiris.exchange-holiday-calendar.v1":
        _invalid()
    # Full schema/provenance/monotonic/gap validation (see calendar_refresh).
    # The seeded file's own sources are legacy provenance; any refresh must
    # have passed merge_refresh before landing here. Invalid data fails
    # closed at load instead of being read as an always-open calendar.
    from .calendar_refresh import validate_calendar_payload

    try:
        validate_calendar_payload(payload, existing=payload)
    except ValueError as exc:
        raise ValueError("invalid_exchange_holiday_calendar") from exc
    sources = payload.get("sources")
    venues = payload.get("venues")
    if not isinstance(sources, dict) or not sources or not isinstance(venues, dict) or not venues:
        _invalid()
    for source_id, source in sources.items():
        if not isinstance(source_id, str) or not source_id.strip() \
                or not isinstance(source, dict):
            _invalid()
        url, published = source.get("url"), source.get("published")
        if not isinstance(url, str) or not url.startswith("https://") \
                or any(char.isspace() for char in url):
            _invalid()
        _strict_date(published)
        for field in ("publisher", "title"):
            if field in source and (not isinstance(source[field], str)
                                    or not source[field].strip()):
                _invalid()
    compiled = {}
    for venue, body in venues.items():
        if not isinstance(venue, str) or not _VENUE_RE.fullmatch(venue) \
                or not isinstance(body, dict):
            _invalid()
        start = _strict_date(body.get("coverage_start"))
        end = _strict_date(body.get("coverage_end"))
        if end < start:
            _invalid()
        tz_name = body.get("timezone")
        if not isinstance(tz_name, str) or not tz_name.strip():
            _invalid()
        try:
            ZoneInfo(tz_name)
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            _invalid()
        holiday_rows = body.get("holidays", [])
        early_rows = body.get("early_closes", [])
        if not isinstance(holiday_rows, list) or not isinstance(early_rows, list):
            _invalid()
        holidays = []
        seen = set()
        for row in holiday_rows:
            if not isinstance(row, dict) or set(row) != {"date", "name", "source"}:
                _invalid()
            holiday = _strict_date(row["date"])
            source_id = row["source"]
            source = sources.get(source_id) if isinstance(source_id, str) else None
            if source is None or not isinstance(row["name"], str) \
                    or not row["name"].strip():
                _invalid()
            # Seeded holidays are weekday full closes; weekend closes are
            # enforced separately and must not be double-counted as cited.
            if not start <= holiday <= end or holiday in seen \
                    or holiday.weekday() >= 5:
                _invalid()
            seen.add(holiday)
            holidays.append({
                "date": holiday,
                "name": row["name"],
                "source": source_id,
                "effective_at": datetime.fromisoformat(source["published"]).replace(tzinfo=timezone.utc),
            })
        early_closes = []
        early_seen = set()
        for row in early_rows:
            if not isinstance(row, dict) \
                    or set(row) != {"date", "name", "close", "source"}:
                _invalid()
            session_day = _strict_date(row["date"])
            close_at = row["close"]
            source_id = row["source"]
            source = sources.get(source_id) if isinstance(source_id, str) else None
            if (
                not isinstance(close_at, str)
                or len(close_at) != 5
                or close_at[2] != ":"
                or not close_at[:2].isdigit()
                or not close_at[3:].isdigit()
                or not 0 <= int(close_at[:2]) <= 23
                or not 0 <= int(close_at[3:]) <= 59
                or close_at in {"00:00", "24:00"}
            ):
                _invalid()
            if source is None or not isinstance(row["name"], str) \
                    or not row["name"].strip():
                _invalid()
            if (
                not start <= session_day <= end
                or session_day in seen
                or session_day in early_seen
                or session_day.weekday() >= 5
            ):
                _invalid()
            early_seen.add(session_day)
            early_closes.append({
                "date": session_day,
                "name": row["name"],
                "close": close_at,
                "source": source_id,
                "effective_at": datetime.fromisoformat(source["published"]).replace(tzinfo=timezone.utc),
            })
        compiled[venue] = {"start": start, "end": end, "timezone": tz_name,
                           "holidays": holidays, "early_closes": early_closes}
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "sources": sources,
        "venues": compiled,
        "venue_names": sorted(compiled),
    }


@lru_cache(maxsize=1)
def calendar() -> dict[str, Any]:
    return _load()


def summary() -> dict[str, Any]:
    """Public description of the seeded coverage. Not a broker calendar."""
    loaded = calendar()
    venues = []
    for name in loaded["venue_names"]:
        body = loaded["venues"][name]
        venues.append({
            "venue": name,
            "coverage_start": body["start"].isoformat(),
            "coverage_end": body["end"].isoformat(),
            "holiday_count": len(body["holidays"]),
            "early_close_count": len(body["early_closes"]),
            "timezone": body["timezone"],
        })
    return {
        "schema": "osiris.exchange-holiday-calendar.v1",
        "sha256": loaded["sha256"],
        "venues": venues,
        "sources": [
            {
                "id": key,
                "title": value.get("title"),
                "published": value.get("published"),
                "url": value["url"],
                "kind": value.get("kind", "legacy_exchange_notice"),
                "retrieved": value.get("retrieved"),
                "licence_note": value.get("licence_note"),
            }
            for key, value in sorted(loaded["sources"].items())
        ],
        "early_closes_seeded": any(body["early_closes"] for body in loaded["venues"].values()),
        "bse_seeded": "BSE" in loaded["venues"],
        "live_calendar_feed": False,
        "live_trading_authorized": False,
    }


def session_holiday_reason(venue: object, local_day: date, as_of: datetime) -> str | None:
    """Return a refusal reason, or None when the local date is a covered weekday.

    ``as_of`` is the decision time. A holiday published after that time is not
    yet in force.
    """
    if not isinstance(venue, str) or not venue.strip():
        return "exchange_calendar_unavailable"
    if isinstance(local_day, datetime):
        local_day = local_day.date()
    if not isinstance(local_day, date) or not isinstance(as_of, datetime):
        return "exchange_calendar_unavailable"
    loaded = calendar()
    body = loaded["venues"].get(venue.strip().upper())
    if body is None:
        return "exchange_calendar_unavailable"
    if local_day < body["start"] or local_day > body["end"]:
        return "exchange_calendar_out_of_range"
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        return "exchange_calendar_unavailable"
    known = as_of.astimezone(timezone.utc)
    for holiday in body["holidays"]:
        if holiday["date"] == local_day and holiday["effective_at"] <= known:
            return "exchange_holiday"
    return None


def session_early_close(venue: object, local_day: date, as_of: datetime) -> str | None:
    """Return the local HH:MM early close, or None when the full session stands.

    Calendar errors belong to ``session_holiday_reason``. This returns None
    when the venue is unknown, the date is outside coverage, or the source
    was not yet published.
    """
    if not isinstance(venue, str) or not venue.strip():
        return None
    if isinstance(local_day, datetime):
        local_day = local_day.date()
    if not isinstance(local_day, date) or not isinstance(as_of, datetime):
        return None
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        return None
    loaded = calendar()
    body = loaded["venues"].get(venue.strip().upper())
    if body is None or local_day < body["start"] or local_day > body["end"]:
        return None
    known = as_of.astimezone(timezone.utc)
    for row in body["early_closes"]:
        if row["date"] == local_day and row["effective_at"] <= known:
            return row["close"]
    return None
