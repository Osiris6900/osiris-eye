"""RBAC-gated deepening endpoints for Systems 61 and 63 (batch G).

Mounted under ``/api/v1/intelligence/dashboard/systems-g/`` so the
shared-token middleware exemption and the control-plane role gate
apply exactly as for the dedicated-systems dashboard:
``research-read`` is required, a ``viewer`` token gets 403, anonymous
401, unconfigured RBAC 503.  Both endpoints are stateless evaluations
over caller-supplied snapshots; nothing is deployed, routed, or
executed.  Paper-only: ``live_trading_authorized`` is always False,
system 61 never deploys to production and system 63 never routes.
"""
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .advanced_intelligence import require_research_read
from .deployment_rollout_engine import (
    RolloutRejected,
    evaluate_deployment_rollout,
)
from .venue_path_engine import (
    VenuePathRejected,
    evaluate_venue_path_intelligence,
)

router = APIRouter(prefix="/api/v1/intelligence/dashboard/systems-g",
                   tags=["Systems G 61/63 deepening"])

_REJECTED = (RolloutRejected, VenuePathRejected,
             ValueError, TypeError, OverflowError)


def _respond(payload: dict[str, Any], actor: dict) -> JSONResponse:
    return JSONResponse(
        content={**payload, "role": actor["role"],
                 "live_trading_authorized": False},
        headers={"Cache-Control": "no-store"})


def _evaluate(fn, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return fn(payload)
    except _REJECTED as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/61/deployment-rollout")
def post_deployment_rollout(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: Annotated[dict[str, Any], Body()],
):
    """System 61: staged paper-canary gates + rollback plan.

    Decision only -- ``deployed`` is always False and the rollback
    plan steps are non-executable without operator approval.
    """
    return _respond(_evaluate(evaluate_deployment_rollout, payload), actor)


@router.post("/63/venue-path")
def post_venue_path(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: Annotated[dict[str, Any], Body()],
):
    """System 63: network path + history + circuit + paper split.

    Plan only -- ``routed`` is always False and no venue is contacted.
    """
    return _respond(
        _evaluate(evaluate_venue_path_intelligence, payload), actor)
