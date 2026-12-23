"""Persistent instrument master HTTP API. Reads are seeded from the checked-in fixture."""
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .exchange_holiday_calendar import summary as holiday_calendar_summary
from .instrument_master import InstrumentMasterStore, instrument_db_path

router = APIRouter(tags=["instrument-master"])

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



def _store() -> InstrumentMasterStore:
    store = InstrumentMasterStore(instrument_db_path())
    store.ensure_seeded()
    return store


@router.get("/market-data/instruments/catalog")
def instrument_catalog(actor=Depends(_require_research_read)):
    """Read-only security master. This route does not accept writes or live orders."""
    store = _store()
    items = store.list_master()
    actions = store.list_corporate_actions()
    return {
        "catalog_version": store.catalog_version(),
        "count": len(items),
        "instruments": items,
        "corporate_actions": actions,
        "corporate_actions_applied_to_positions": False,
        "trading_hours_enforced": True,
        "exchange_weekends_enforced": True,
        "exchange_holidays_enforced": True,
        "exchange_holiday_calendar": holiday_calendar_summary(),
        "catalog_persisted": True,
        "exchange_connectivity_verified": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }


@router.post("/market-data/instruments")
def put_instrument(payload: dict[str, Any]):
    try:
        return _store().put(
            payload.get("instrument", {}),
            source=payload.get("source", "operator"),
            effective_at=payload.get("effective_at"),
        )
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/market-data/instruments")
def search_instruments(
    asset_class: str | None = None,
    venue: str | None = None,
    symbol: str | None = None,
    as_of: str | None = None,
    limit: int = Query(100, ge=1, le=1000),
    actor=Depends(_require_research_read),
):
    try:
        store = _store()
        items = store.search(
            asset_class=asset_class, venue=venue, symbol=symbol, as_of=as_of, limit=limit,
        )
        return {
            "count": len(items),
            "instruments": items,
            "catalog_version": store.catalog_version(),
            "catalog_persisted": True,
            "exchange_connectivity_verified": False,
            "live_execution": False,
            "live_trading_authorized": False,
        }
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/market-data/instruments/provider-mappings/resolve")
def resolve_mapping(provider: str, provider_symbol: str, as_of: str | None = None,
                    actor=Depends(_require_research_read)):
    """Point-in-time provider symbol. A tie is refused. This is not a licence."""
    try:
        result = _store().resolve_unique(provider, provider_symbol, as_of=as_of)
    except ValueError as exc:
        status = 409 if str(exc) == "ambiguous_provider_symbol" else 422
        raise HTTPException(status, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "provider_mapping_not_found")
    return {
        **result,
        "vendor_rights_verified": False,
        "live_trading_authorized": False,
    }


@router.post("/market-data/instruments/provider-mappings")
def put_mapping(payload: dict[str, Any]):
    try:
        return _store().put_mapping(
            provider=payload.get("provider"),
            provider_symbol=payload.get("provider_symbol"),
            instrument_id=payload.get("instrument_id"),
            source=payload.get("source", "operator"),
            effective_at=payload.get("effective_at"),
        )
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
