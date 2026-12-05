"""Persistent instrument master HTTP API. Reads are seeded from the checked-in fixture."""
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from .exchange_holiday_calendar import summary as holiday_calendar_summary
from .instrument_master import InstrumentMasterStore, instrument_db_path

router = APIRouter(tags=["instrument-master"])


def _store() -> InstrumentMasterStore:
    store = InstrumentMasterStore(instrument_db_path())
    store.ensure_seeded()
    return store


@router.get("/market-data/instruments/catalog")
def instrument_catalog():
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
def resolve_mapping(provider: str, provider_symbol: str, as_of: str | None = None):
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
