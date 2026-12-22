"""RBAC-gated endpoints for dedicated Systems 38/49/56/58/61/63.

Mounted under ``/api/v1/intelligence/dashboard/dedicated/`` so the
shared-token middleware exemption and the control-plane role gate
apply exactly as for the systems-status dashboard: ``research-read``
is required, a ``viewer`` token gets 403, anonymous 401, unconfigured
RBAC 503.  Every endpoint is a stateless evaluation over
caller-supplied snapshots (ephemeral in-memory stores/controllers);
nothing is persisted, routed, deployed, or executed.  Paper-only:
``live_trading_authorized`` is always False.
"""
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .advanced_intelligence import require_research_read
from .distributed_ai_runtime import TrainingRejected, run_local_training
from .formal_verification import (
    VerificationRejected,
    verify_risk_and_kill_switch,
)
from .knowledge_graph import GraphRejected, evaluate_knowledge_graph
from .model_rollback import RollbackRejected, evaluate_model_rollback
from .pit_store import PitRejected, evaluate_pit_store
from .venue_intelligence import VenueRejected, compare_venues

router = APIRouter(prefix="/api/v1/intelligence/dashboard/dedicated",
                   tags=["Dedicated systems 38/49/56/58/61/63"])

_REJECTED = (PitRejected, GraphRejected, TrainingRejected,
             VerificationRejected, RollbackRejected, VenueRejected,
             ValueError, TypeError, OverflowError)


def _respond(payload: dict[str, Any], actor: dict) -> JSONResponse:
    return JSONResponse(
        content={**payload, "role": actor["role"],
                 "live_trading_authorized": False},
        headers={"Cache-Control": "no-store"})


def _evaluate(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except _REJECTED as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/pit-store")
def post_pit_store(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    """System 38: bitemporal PIT store + backfill detection."""
    return _respond(_evaluate(evaluate_pit_store,
                              payload.get("records"),
                              payload.get("queries")), actor)


@router.post("/knowledge-graph")
def post_knowledge_graph(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    """System 49: knowledge-graph storage + relationship engine."""
    return _respond(_evaluate(evaluate_knowledge_graph,
                              payload.get("nodes"), payload.get("edges"),
                              payload.get("queries")), actor)


@router.post("/distributed-ai")
def post_distributed_ai(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    """System 56: local training runtime (honestly not distributed)."""
    return _respond(_evaluate(run_local_training, payload), actor)


@router.post("/formal-verification")
def post_formal_verification(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(default={}),
):
    """System 58: bounded model checking + property verification."""
    allowed = {"max_exposure_units", "max_loss_units", "max_depth",
               "samples"}
    if set(payload) - allowed:
        raise HTTPException(422, "unknown_field")
    return _respond(_evaluate(verify_risk_and_kill_switch, **payload),
                    actor)


@router.post("/model-rollback")
def post_model_rollback(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    """System 61: shadow compare + explicit/auto rollback replay."""
    return _respond(_evaluate(evaluate_model_rollback, payload), actor)


@router.post("/venue-intelligence")
def post_venue_intelligence(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    """System 63: venue comparison (paper only, routed=false)."""
    return _respond(_evaluate(
        compare_venues, payload.get("venues"),
        order_size=payload.get("order_size", 1.0),
        max_quote_age_seconds=payload.get("max_quote_age_seconds", 60.0)),
        actor)
