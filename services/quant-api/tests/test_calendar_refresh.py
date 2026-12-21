"""Calendar coverage refresh: provenance, gaps, monotonicity, 2027 seed.

Refresh is fail-closed: unprovenanced or gapped data is rejected and the
seeded calendar is unchanged, so dates outside coverage keep refusing.
XNYS 2027 is rule-derived from the public NYSE holiday rules and must
stay labelled as such -- it is not licensed vendor data.
"""
from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from osiris_api.calendar_refresh import (
    RULE_DERIVED_LABEL,
    derive_xnys_year,
    merge_refresh,
    validate_calendar_payload,
)
from osiris_api.exchange_holiday_calendar import (
    session_early_close,
    session_holiday_reason,
    summary,
)

SEEDED = json.loads(
    (Path(__file__).parent.parent / "src" / "osiris_api" / "exchange_holiday_calendar.json")
    .read_text(encoding="utf-8")
)
AS_OF = datetime(2026, 12, 22, tzinfo=UTC)


def _fragment(**overrides):
    fragment = derive_xnys_year(2028, derived_on=date(2026, 12, 22))
    fragment.update(overrides)
    return fragment


def test_seeded_calendar_validates_and_2027_is_labelled_rule_derived():
    validate_calendar_payload(SEEDED, existing=SEEDED)
    source = SEEDED["sources"]["xnys-rule-derived-2027"]
    assert source["kind"] == "rule_derived_public_schedule"
    assert RULE_DERIVED_LABEL in source["licence_note"]
    assert source["retrieved"] == "2026-12-22"
    assert source["derivation"]
    assert any(RULE_DERIVED_LABEL in note for note in SEEDED["notes"])
    body = summary()
    xnys = next(row for row in body["venues"] if row["venue"] == "XNYS")
    assert xnys["coverage_end"] == "2027-12-31"
    labelled = next(row for row in body["sources"] if row["id"] == "xnys-rule-derived-2027")
    assert labelled["kind"] == "rule_derived_public_schedule"
    assert RULE_DERIVED_LABEL in labelled["licence_note"]
    assert body["live_calendar_feed"] is False


def test_2027_holidays_correct():
    holidays = {
        row["date"]: row["name"]
        for row in SEEDED["venues"]["XNYS"]["holidays"]
        if row["date"].startswith("2027-")
    }
    assert holidays == {
        "2027-01-01": "New Year's Day",  # Friday
        "2027-01-18": "Martin Luther King, Jr. Day",
        "2027-02-15": "Washington's Birthday",
        "2027-03-26": "Good Friday",
        "2027-05-31": "Memorial Day",
        "2027-06-18": "Juneteenth National Independence Day observed",
        "2027-07-05": "Independence Day observed",
        "2027-09-06": "Labor Day",
        "2027-11-25": "Thanksgiving Day",
        "2027-12-24": "Christmas Day observed",
    }
    assert date(2027, 1, 1).weekday() == 4  # Friday
    assert date(2027, 11, 25).weekday() == 3  # Thursday
    for day in holidays:
        assert session_holiday_reason("XNYS", date.fromisoformat(day), AS_OF) == "exchange_holiday"
    # Only the unambiguous early close is seeded; Jul 2 / Dec 24 guesses are not.
    early = [
        row["date"]
        for row in SEEDED["venues"]["XNYS"]["early_closes"]
        if row["date"].startswith("2027-")
    ]
    assert early == ["2027-11-26"]
    assert session_early_close("XNYS", date(2027, 11, 26), AS_OF) == "13:00"
    assert session_early_close("XNYS", date(2027, 7, 2), AS_OF) is None


def test_outside_coverage_still_fails_closed():
    assert session_holiday_reason("XNYS", date(2028, 1, 3), AS_OF) == "exchange_calendar_out_of_range"
    assert session_holiday_reason("XNYS", date(2023, 12, 29), AS_OF) == "exchange_calendar_out_of_range"
    # NSE was not extended by the XNYS refresh.
    assert session_holiday_reason("NSE", date(2027, 1, 4), AS_OF) == "exchange_calendar_out_of_range"
    # An ordinary covered weekday is open.
    assert session_holiday_reason("XNYS", date(2027, 1, 4), AS_OF) is None


def test_derivation_reproduces_seeded_2026_rules():
    fragment = derive_xnys_year(2026, derived_on=date(2025, 12, 1))
    derived = {row["date"] for row in fragment["venues"]["XNYS"]["holidays"]}
    seeded = {
        row["date"]
        for row in SEEDED["venues"]["XNYS"]["holidays"]
        if row["date"].startswith("2026-")
    }
    assert derived == seeded


def test_merge_extends_contiguously_and_is_append_only():
    merged = merge_refresh(SEEDED, _fragment())
    assert merged["venues"]["XNYS"]["coverage_end"] == "2028-12-31"
    # 2028 New Year's Day is a Saturday: NYSE does not observe it on Dec 31.
    dates = {row["date"] for row in merged["venues"]["XNYS"]["holidays"]}
    assert "2027-12-31" not in dates and "2028-01-01" not in dates
    for row in SEEDED["venues"]["XNYS"]["holidays"]:
        assert row in merged["venues"]["XNYS"]["holidays"]


def test_unprovenanced_refresh_rejected():
    fragment = _fragment()
    source = next(iter(fragment["sources"].values()))
    for field in ("licence_note", "retrieved", "kind", "derivation", "url", "published"):
        broken = copy.deepcopy(fragment)
        del next(iter(broken["sources"].values()))[field]
        with pytest.raises(ValueError, match="unprovenanced"):
            merge_refresh(SEEDED, broken)
    # Rule-derived rows without the exact licence label are rejected.
    broken = copy.deepcopy(fragment)
    next(iter(broken["sources"].values()))["licence_note"] = "public data"
    with pytest.raises(ValueError, match="unprovenanced"):
        merge_refresh(SEEDED, broken)
    # A row citing an unknown source is rejected.
    broken = copy.deepcopy(fragment)
    broken["venues"]["XNYS"]["holidays"][0]["source"] = "some-vendor"
    with pytest.raises(ValueError, match="unprovenanced"):
        merge_refresh(SEEDED, broken)
    assert source["kind"] == "rule_derived_public_schedule"


def test_gapped_refresh_rejected():
    # Coverage starting after the seeded end + 1 leaves an unseeded gap.
    fragment = derive_xnys_year(2029, derived_on=date(2026, 12, 22))
    with pytest.raises(ValueError, match="calendar_coverage_gap"):
        merge_refresh(SEEDED, fragment)
    # Extending coverage over a year with no seeded holidays is a gap too.
    fragment = _fragment()
    fragment["venues"]["XNYS"]["holidays"] = []
    fragment["venues"]["XNYS"]["early_closes"] = []
    with pytest.raises(ValueError, match="calendar_coverage_gap"):
        merge_refresh(SEEDED, fragment)


def test_non_monotonic_refresh_rejected():
    # Rewriting a seeded row under the same date.
    fragment = _fragment()
    fragment["venues"]["XNYS"]["coverage_start"] = "2027-01-01"
    fragment["venues"]["XNYS"]["holidays"].insert(
        0, {"date": "2027-01-01", "name": "Renamed", "source": "xnys-rule-derived-2028"}
    )
    with pytest.raises(ValueError, match="not_monotonic|unprovenanced"):
        merge_refresh(SEEDED, fragment)
    # Shrinking coverage.
    fragment = _fragment()
    fragment["venues"]["XNYS"]["coverage_end"] = "2027-06-30"
    fragment["venues"]["XNYS"]["holidays"] = []
    fragment["venues"]["XNYS"]["early_closes"] = []
    with pytest.raises(ValueError):
        merge_refresh(SEEDED, fragment)
    # Unsorted / duplicate rows.
    payload = copy.deepcopy(SEEDED)
    payload["venues"]["XNYS"]["holidays"].reverse()
    with pytest.raises(ValueError, match="not_monotonic"):
        validate_calendar_payload(payload, existing=SEEDED)


def test_rejected_refresh_leaves_seeded_calendar_untouched():
    before = copy.deepcopy(SEEDED)
    with pytest.raises(ValueError):
        merge_refresh(SEEDED, derive_xnys_year(2030, derived_on=date(2026, 12, 22)))
    assert SEEDED == before
