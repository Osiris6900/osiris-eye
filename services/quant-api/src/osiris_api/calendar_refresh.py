"""Fail-closed refresh mechanism for the seeded exchange holiday calendar.

The seeded calendar (``exchange_holiday_calendar.json``) is paper-only
reference data. Extending its coverage must never silently invent sessions:
a refresh payload is accepted only when every added row carries provenance
(source, publication date, retrieval date and a licence note), coverage
extends contiguously with no gaps, and previously seeded rows are never
removed or rewritten (append-only / monotonic). Anything else raises
``ValueError`` and the existing calendar stays in force, so dates outside
coverage keep failing closed in ``exchange_holiday_calendar``.

Two kinds of source are recognised:

* ``exchange_notice`` -- a holiday list published by the venue itself.
* ``rule_derived_public_schedule`` -- dates computed locally from the
  venue's public holiday rules. These must carry the exact licence label
  ``rule-derived public schedule, not licensed vendor data`` plus a
  derivation note, and uncertain dates must be excluded rather than
  guessed. Rule-derived rows are a stopgap until a sourced exchange
  notice supersedes them; they are never licensed vendor data.
"""
from __future__ import annotations

import copy
from datetime import date, timedelta
from typing import Any

SCHEMA = "osiris.exchange-holiday-calendar.v1"
RULE_DERIVED_LABEL = "rule-derived public schedule, not licensed vendor data"
SOURCE_KINDS = frozenset({"exchange_notice", "rule_derived_public_schedule"})


def _fail(code: str) -> None:
    raise ValueError(code)


def _parse_date(value: object, code: str) -> date:
    if not isinstance(value, str):
        _fail(code)
    try:
        return date.fromisoformat(value)  # type: ignore[arg-type]
    except ValueError:
        _fail(code)
    raise AssertionError("unreachable")


def _validate_source(source_id: str, source: object, *, legacy: bool) -> None:
    """Provenance gate for one source entry.

    ``legacy`` sources already present unchanged in the seeded calendar
    predate the retrieved/licence fields; they still need a publisher,
    title, publication date and https URL. Every new or changed source
    must carry the full provenance set.
    """
    if not isinstance(source, dict):
        _fail("calendar_source_unprovenanced")
    for field in ("publisher", "title", "published", "url"):
        if not isinstance(source.get(field), str) or not source[field].strip():
            _fail("calendar_source_unprovenanced")
    published = _parse_date(source["published"], "calendar_source_unprovenanced")
    if not source["url"].startswith("https://"):
        _fail("calendar_source_unprovenanced")
    if legacy:
        return
    kind = source.get("kind")
    if kind not in SOURCE_KINDS:
        _fail("calendar_source_unprovenanced")
    licence = source.get("licence_note")
    if not isinstance(licence, str) or not licence.strip():
        _fail("calendar_source_unprovenanced")
    retrieved = _parse_date(source.get("retrieved"), "calendar_source_unprovenanced")
    if retrieved < published:
        _fail("calendar_source_unprovenanced")
    if kind == "rule_derived_public_schedule":
        if RULE_DERIVED_LABEL not in licence:
            _fail("calendar_source_unprovenanced")
        derivation = source.get("derivation")
        if not isinstance(derivation, str) or not derivation.strip():
            _fail("calendar_source_unprovenanced")


def _validate_rows(
    rows: object,
    *,
    sources: dict[str, Any],
    start: date,
    end: date,
    early: bool,
) -> list[date]:
    if not isinstance(rows, list):
        _fail("calendar_schema_invalid")
    days: list[date] = []
    for row in rows:
        if not isinstance(row, dict):
            _fail("calendar_schema_invalid")
        day = _parse_date(row.get("date"), "calendar_schema_invalid")
        if not isinstance(row.get("name"), str) or not row["name"].strip():
            _fail("calendar_schema_invalid")
        source_id = row.get("source")
        if not isinstance(source_id, str) or source_id not in sources:
            _fail("calendar_row_unprovenanced")
        published = _parse_date(sources[source_id]["published"], "calendar_source_unprovenanced")
        if published > day:
            # A holiday cannot be seeded from a source published after it.
            _fail("calendar_row_unprovenanced")
        if not start <= day <= end:
            _fail("calendar_row_outside_coverage")
        if day.weekday() >= 5:
            _fail("calendar_row_weekend")
        if early:
            close = row.get("close")
            if (
                not isinstance(close, str)
                or len(close) != 5
                or close[2] != ":"
                or not close[:2].isdigit()
                or not close[3:].isdigit()
                or not 0 <= int(close[:2]) <= 23
                or not 0 <= int(close[3:]) <= 59
                or close in {"00:00", "24:00"}
            ):
                _fail("calendar_schema_invalid")
        days.append(day)
    if days != sorted(days) or len(set(days)) != len(days):
        _fail("calendar_rows_not_monotonic")
    return days


def validate_calendar_payload(
    payload: object,
    *,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a full calendar payload, optionally against the seeded one.

    With ``existing`` given, sources already seeded unchanged are treated
    as legacy provenance, and coverage/rows must be a monotonic
    (append-only, gap-free) extension of the seeded calendar.
    """
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        _fail("calendar_schema_invalid")
    sources = payload.get("sources")
    venues = payload.get("venues")
    if not isinstance(sources, dict) or not sources:
        _fail("calendar_schema_invalid")
    if not isinstance(venues, dict) or not venues:
        _fail("calendar_schema_invalid")
    existing_sources = (existing or {}).get("sources", {})
    for source_id, source in sources.items():
        if not isinstance(source_id, str) or not source_id.strip():
            _fail("calendar_source_unprovenanced")
        legacy = existing_sources.get(source_id) == source
        _validate_source(source_id, source, legacy=legacy)
    # Seeded sources may not be dropped or rewritten by a refresh.
    for source_id, source in existing_sources.items():
        if sources.get(source_id) != source:
            _fail("calendar_refresh_not_monotonic")

    existing_venues = (existing or {}).get("venues", {})
    for venue in existing_venues:
        if venue not in venues:
            _fail("calendar_refresh_not_monotonic")

    for venue, body in venues.items():
        if not isinstance(venue, str) or not venue.strip() or not isinstance(body, dict):
            _fail("calendar_schema_invalid")
        if not isinstance(body.get("timezone"), str) or not body["timezone"].strip():
            _fail("calendar_schema_invalid")
        start = _parse_date(body.get("coverage_start"), "calendar_schema_invalid")
        end = _parse_date(body.get("coverage_end"), "calendar_schema_invalid")
        if end < start:
            _fail("calendar_schema_invalid")
        holidays = _validate_rows(
            body.get("holidays", []), sources=sources, start=start, end=end, early=False
        )
        early_closes = _validate_rows(
            body.get("early_closes", []), sources=sources, start=start, end=end, early=True
        )
        if set(holidays) & set(early_closes):
            _fail("calendar_schema_invalid")
        # Gap gate: every calendar year fully inside coverage must carry
        # at least one seeded holiday. A silently empty year would be
        # read as "open every weekday", which is exactly the fabrication
        # this mechanism exists to prevent.
        holiday_years = {day.year for day in holidays}
        for year in range(start.year, end.year + 1):
            if (
                date(year, 1, 1) >= start
                and date(year, 12, 31) <= end
                and year not in holiday_years
            ):
                _fail("calendar_coverage_gap")
        prior = existing_venues.get(venue)
        if prior is not None:
            prior_start = _parse_date(prior.get("coverage_start"), "calendar_schema_invalid")
            prior_end = _parse_date(prior.get("coverage_end"), "calendar_schema_invalid")
            if start > prior_start or end < prior_end:
                _fail("calendar_refresh_not_monotonic")
            for key in ("holidays", "early_closes"):
                prior_rows = prior.get(key, [])
                new_rows = body.get(key, [])
                for row in prior_rows:
                    if row not in new_rows:
                        _fail("calendar_refresh_not_monotonic")
    return payload  # type: ignore[return-value]


def merge_refresh(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge an operator-supplied refresh fragment into the seeded calendar.

    The fragment uses the same schema and may add sources and, per venue,
    extend coverage and append rows. Coverage for an already-seeded venue
    must start no later than the day after the seeded coverage ends
    (otherwise the interval between would be an unseeded gap), seeded
    rows must be repeated verbatim or omitted, never altered. Returns the
    merged payload after full validation; raises ``ValueError`` and
    changes nothing on any violation.
    """
    # The seeded calendar's own sources are legacy provenance by definition.
    validate_calendar_payload(existing, existing=existing)
    if not isinstance(incoming, dict) or incoming.get("schema") != SCHEMA:
        _fail("calendar_schema_invalid")
    merged = copy.deepcopy(existing)
    for source_id, source in (incoming.get("sources") or {}).items():
        if source_id in merged["sources"] and merged["sources"][source_id] != source:
            _fail("calendar_refresh_not_monotonic")
        merged["sources"][source_id] = copy.deepcopy(source)
    incoming_venues = incoming.get("venues")
    if not isinstance(incoming_venues, dict) or not incoming_venues:
        _fail("calendar_schema_invalid")
    for venue, body in incoming_venues.items():
        if not isinstance(body, dict):
            _fail("calendar_schema_invalid")
        start = _parse_date(body.get("coverage_start"), "calendar_schema_invalid")
        end = _parse_date(body.get("coverage_end"), "calendar_schema_invalid")
        if end < start:
            _fail("calendar_schema_invalid")
        current = merged["venues"].get(venue)
        if current is None:
            merged["venues"][venue] = copy.deepcopy(body)
            continue
        current_start = _parse_date(current["coverage_start"], "calendar_schema_invalid")
        current_end = _parse_date(current["coverage_end"], "calendar_schema_invalid")
        if start > current_end + timedelta(days=1):
            _fail("calendar_coverage_gap")
        if start < current_start:
            # Backfill: every year newly covered must bring seeded rows,
            # otherwise the backfilled interval reads as always-open.
            new_years = set(range(start.year, current_start.year + 1))
            row_years = {
                _parse_date(row.get("date"), "calendar_schema_invalid").year
                for row in body.get("holidays", [])
                if isinstance(row, dict)
            }
            if not new_years <= row_years:
                _fail("calendar_coverage_gap")
        if end < current_end:
            _fail("calendar_refresh_not_monotonic")
        if body.get("timezone") not in (None, current.get("timezone")):
            _fail("calendar_refresh_not_monotonic")
        for key in ("holidays", "early_closes"):
            rows = {row["date"]: row for row in current.get(key, [])}
            for row in body.get(key, []):
                if not isinstance(row, dict) or "date" not in row:
                    _fail("calendar_schema_invalid")
                prior_row = rows.get(row["date"])
                if prior_row is not None and prior_row != row:
                    _fail("calendar_refresh_not_monotonic")
                rows[row["date"]] = copy.deepcopy(row)
            if rows:
                current[key] = [rows[day] for day in sorted(rows)]
        current["coverage_start"] = min(current_start, start).isoformat()
        current["coverage_end"] = max(current_end, end).isoformat()
    notes = incoming.get("notes") or []
    if notes:
        merged.setdefault("notes", [])
        for note in notes:
            if note not in merged["notes"]:
                merged["notes"].append(note)
    return validate_calendar_payload(merged, existing=existing)


# --- XNYS rule derivation -------------------------------------------------
#
# Public NYSE holiday rules (venue-local America/New_York):
#   fixed dates  Jan 1, Jun 19, Jul 4, Dec 25 -- a Saturday holiday is
#                observed the Friday before and a Sunday holiday the
#                Monday after, EXCEPT New Year's Day on a Saturday,
#                which NYSE does not observe on the preceding Friday.
#   weekday rules MLK Day 3rd Mon Jan, Washington's Birthday 3rd Mon Feb,
#                Memorial Day last Mon May, Labor Day 1st Mon Sep,
#                Thanksgiving 4th Thu Nov.
#   Good Friday  the Friday before Easter Sunday (Gregorian computus).
# Early closes (13:00) only where the rule is unambiguous: the day after
# Thanksgiving, Christmas Eve when it is a weekday and not itself the
# observed Christmas holiday, and Jul 3 when it is a weekday and not the
# observed Independence Day. Anything else (e.g. an early close on Jul 2
# when Jul 4 is a Sunday) is uncertain and is excluded, not guessed.


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter_sunday(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _observed(nominal: date, *, new_year: bool = False) -> date | None:
    if nominal.weekday() == 5:  # Saturday
        if new_year:
            return None  # NYSE does not observe it on the Friday before.
        return nominal - timedelta(days=1)
    if nominal.weekday() == 6:  # Sunday
        return nominal + timedelta(days=1)
    return nominal


def derive_xnys_year(year: int, *, derived_on: date) -> dict[str, Any]:
    """Build a refresh fragment for one XNYS year from the public rules."""
    if derived_on >= date(year, 1, 1):
        _fail("calendar_derivation_too_late")
    source_id = f"xnys-rule-derived-{year}"
    fixed = [
        (date(year, 1, 1), "New Year's Day", True),
        (date(year, 6, 19), "Juneteenth National Independence Day", False),
        (date(year, 7, 4), "Independence Day", False),
        (date(year, 12, 25), "Christmas Day", False),
    ]
    holidays: list[tuple[date, str]] = []
    for nominal, name, new_year in fixed:
        observed = _observed(nominal, new_year=new_year)
        if observed is None or observed.year != year:
            continue
        label = name if observed == nominal else f"{name} observed"
        holidays.append((observed, label))
    holidays += [
        (_nth_weekday(year, 1, 0, 3), "Martin Luther King, Jr. Day"),
        (_nth_weekday(year, 2, 0, 3), "Washington's Birthday"),
        (_easter_sunday(year) - timedelta(days=2), "Good Friday"),
        (_last_weekday(year, 5, 0), "Memorial Day"),
        (_nth_weekday(year, 9, 0, 1), "Labor Day"),
        (_nth_weekday(year, 11, 3, 4), "Thanksgiving Day"),
    ]
    holidays.sort()
    holiday_days = {day for day, _ in holidays}
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    early: list[tuple[date, str]] = [(thanksgiving + timedelta(days=1), "Day after Thanksgiving")]
    for candidate, name in (
        (date(year, 7, 3), "Day before Independence Day"),
        (date(year, 12, 24), "Christmas Eve"),
    ):
        if candidate.weekday() < 5 and candidate not in holiday_days:
            early.append((candidate, name))
    early.sort()
    return {
        "schema": SCHEMA,
        "notes": [
            (f"XNYS {year} is {RULE_DERIVED_LABEL}: computed from the public "
            "NYSE holiday rules, not copied from a licensed calendar feed. "
            "Replace with a sourced exchange notice when one is ingested; "
            "uncertain early closes are excluded rather than guessed.")
        ],
        "sources": {
            source_id: {
                "publisher": "Osiris (local derivation)",
                "title": f"XNYS {year} holidays derived from public NYSE holiday rules",
                "kind": "rule_derived_public_schedule",
                "published": derived_on.isoformat(),
                "retrieved": derived_on.isoformat(),
                "url": "https://www.nyse.com/markets/hours-calendars",
                "licence_note": (
                    f"{RULE_DERIVED_LABEL}; public holiday rules only, "
                    "no vendor data redistributed."
                ),
                "derivation": (
                    "Fixed dates Jan 1/Jun 19/Jul 4/Dec 25 with Saturday->Friday "
                    "and Sunday->Monday observance (except New Year's Day on a "
                    "Saturday, which NYSE does not observe); MLK 3rd Mon Jan; "
                    "Washington's Birthday 3rd Mon Feb; Good Friday via "
                    "Gregorian computus; Memorial Day last Mon May; Labor Day "
                    "1st Mon Sep; Thanksgiving 4th Thu Nov. Early close 13:00 "
                    "day after Thanksgiving, plus Jul 3 / Dec 24 only when a "
                    "weekday and not an observed holiday."
                ),
            }
        },
        "venues": {
            "XNYS": {
                "coverage_start": date(year, 1, 1).isoformat(),
                "coverage_end": date(year, 12, 31).isoformat(),
                "timezone": "America/New_York",
                "holidays": [
                    {"date": day.isoformat(), "name": name, "source": source_id}
                    for day, name in holidays
                ],
                "early_closes": [
                    {"date": day.isoformat(), "name": name, "close": "13:00", "source": source_id}
                    for day, name in early
                ],
            }
        },
    }
