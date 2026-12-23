"""HTTP API for operator-supplied, versioned exchange calendars.

Records are operator-supplied and never schedule-verified by import alone;
status responses carry ``schedule_verified=False`` (see exchange_calendar).
"""
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from .exchange_calendar import ExchangeCalendarStore

router = APIRouter(tags=["exchange-calendar"])
calendar_store = ExchangeCalendarStore()

def _require_research_read(request: Request) -> dict:
    """Control-plane RBAC principal for ``research-read`` (fail closed).

    Mirrors ``paper_pipeline_status._require_research_read``: imported
    lazily so this router does not couple to the control plane at
    import time. ``principal`` raises 503 when the control plane /
    admin identity is not configured, 401 for a missing or invalid
    credential (including the shared API token, which is not a role),
    and 403 for a role without the scope (a viewer has only ``read``,
    never ``research-read``). Rejections carry ``Cache-Control:
    no-store`` so a denial is never cached by an intermediary.
    ``main.py`` exempts these exact GET paths from the shared-token
    middleware so this per-role check is the single gate; POST routes
    under the same prefixes keep the shared-token contract.
    Paper-only: no route here submits orders or enables live trading.
    """
    from .control_plane.api import database, principal

    try:
        return principal(request, database(), "research-read")
    except HTTPException as exc:
        headers = dict(exc.headers or {})
        headers.setdefault("Cache-Control", "no-store")
        raise HTTPException(exc.status_code, exc.detail,
                            headers=headers) from None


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
                        calendar_date: str = Query(...), as_of: str | None = None,
                        actor=Depends(_require_research_read)):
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
                      at: str = Query(...), as_of: str | None = None,
                      actor=Depends(_require_research_read)):
    try:
        return calendar_store.status(venue, at, as_of)
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
