"""Role-gated research-only intelligence endpoints (#363).

Sentiment is research data, not health data: the overview and the
ingest write require the same control-plane authorization as the
dashboard (``research-read`` to read, ``research`` with an MFA session
to ingest), so a ``viewer`` role token is denied with 403 and an
unauthenticated caller with 401.  Previously these routes relied only
on the shared ``OSIRIS_API_TOKEN`` middleware, which has no notion of
roles -- in development (no token configured) anyone could read and
ingest sentiment, and in production any holder of the shared token
could, regardless of role.  The satellite route-comparison simulation
keeps the shared-token contract; it carries no sentiment or account
data.  Nothing here enables execution: ``live_trading_authorized`` is
always False.
"""
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .neural_field import SentimentResearch
from .satellite_arb import compare_routes

router = APIRouter(prefix="/api/v1/intelligence", tags=["Intelligence research"])
_sentiment = SentimentResearch()


def _principal(request: Request, scope: str) -> dict:
    """Control-plane RBAC principal for ``scope`` (fail closed).

    Imported lazily: ``control_plane.api`` is mounted by ``main`` after
    this router, and a module-level import would couple the two routers
    at import time for no benefit.  ``principal`` raises 503 when the
    control plane / admin identity is not configured, 401 for a missing
    or invalid credential, and 403 for a role without the scope (a
    viewer has only ``read``, never ``research-read``/``research``) or
    for a bearer token used where an MFA session is required.
    """
    from .control_plane.api import database, principal

    return principal(request, database(), scope)


def require_research_read(request: Request) -> dict:
    return _principal(request, "research-read")


def require_research_write(request: Request) -> dict:
    return _principal(request, "research")


class RouteComparison(BaseModel):
    lat_a: float = Field(ge=-90, le=90)
    lon_a: float = Field(ge=-180, le=180)
    lat_b: float = Field(ge=-90, le=90)
    lon_b: float = Field(ge=-180, le=180)
    fiber_path_factor: float = Field(default=1.3, ge=1, le=10)
    satellite_path_factor: float = Field(default=1.5, ge=1, le=10)


class SentimentInput(BaseModel):
    source: str = Field(min_length=1, max_length=100)
    asset: str = Field(min_length=1, max_length=40)
    sentiment: float = Field(ge=-1, le=1, allow_inf_nan=False)
    intensity: float = Field(ge=0, le=1, allow_inf_nan=False)
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)


@router.post("/satellite/compare-routes")
def satellite_compare(request: RouteComparison):
    return compare_routes(**request.model_dump())


@router.post("/sentiment/ingest")
def ingest_sentiment(
    request: SentimentInput,
    actor: Annotated[dict, Depends(require_research_write)],
):
    result = _sentiment.ingest(**request.model_dump())
    return JSONResponse(
        content={**result, "role": actor["role"],
                 "live_trading_authorized": False},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/dashboard/intelligence-overview")
def intelligence_overview(actor: Annotated[dict, Depends(require_research_read)]):
    return JSONResponse(
        content={
            "mode": "research_only",
            "role": actor["role"],
            "satellite": {"telemetry_connected": False,
                          "arbitrage_verified": False},
            "sentiment": _sentiment.summary(),
            "execution_enabled": False,
            "live_trading_authorized": False,
        },
        headers={"Cache-Control": "no-store"},
    )
