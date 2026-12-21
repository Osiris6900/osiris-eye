"""HTTP API for operator-supplied, versioned exchange calendars.

Records are operator-supplied and never schedule-verified by import alone;
status responses carry ``schedule_verified=False`` (see exchange_calendar).
"""
from typing import Any
from fastapi import APIRouter, HTTPException, Query
from .exchange_calendar import ExchangeCalendarStore

router = APIRouter(tags=["exchange-calendar"])
calendar_store = ExchangeCalendarStore()

@router.post("/market-data/calendars/sessions")
def import_calendar_record(payload: dict[str, Any]):
    # Strict envelope: a typo'd key (e.g. "effective-at") must not silently
    # fall back to effective-now, and trust flags must not ride along.
    if not isinstance(payload, dict) or set(payload) - {"record", "effective_at"} \
            or not isinstance(payload.get("record"), dict):
        raise HTTPException(422, "invalid_calendar_payload")
    try:
        return calendar_store.put(payload["record"],
                                  effective_at=payload.get("effective_at"))
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc

@router.get("/market-data/calendars/sessions")
def get_calendar_record(venue: str = Query(..., min_length=1, max_length=64),
                        calendar_date: str = Query(...), as_of: str | None = None):
    try:
        result = calendar_store.get(venue, calendar_date, as_of)
        if result is None:
            raise HTTPException(404, "calendar_record_not_found")
        return result
    except HTTPException:
        raise
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc

@router.get("/market-data/calendars/status")
def get_market_status(venue: str = Query(..., min_length=1, max_length=64),
                      at: str = Query(...), as_of: str | None = None):
    try:
        return calendar_store.status(venue, at, as_of)
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
