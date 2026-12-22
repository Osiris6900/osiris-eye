"""RBAC-gated dashboard routes for per-system status (slice C).

Mounted under ``/api/v1/intelligence/dashboard/`` so the shared-token
middleware exemption and the control-plane role gate apply exactly as
for the sentiment overview (#363): ``research-read`` is required, a
``viewer`` token gets 403, anonymous 401, unconfigured RBAC 503.
The POST primitives are read-only evaluations over caller-supplied
snapshots; a successful evaluation records that system's run so the
status panel shows an earned health/last-run instead of ``unknown``.
Paper-only: nothing here routes an order or deploys a model.
"""
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .advanced_intelligence import require_research_read
from .systems_status import (
    PRIMITIVE_SYSTEM_IDS,
    evaluate_capacity,
    evaluate_safe_model_deployment,
    evaluate_venue_intelligence,
    record_run,
    systems_status,
)

router = APIRouter(prefix="/api/v1/intelligence/dashboard",
                   tags=["Systems status dashboard"])


def _respond(payload: dict[str, Any], actor: dict) -> JSONResponse:
    return JSONResponse(content={**payload, "role": actor["role"]},
                        headers={"Cache-Control": "no-store"})


def _evaluate(primitive: str, fn, *args, **kwargs) -> dict[str, Any]:
    system_id = PRIMITIVE_SYSTEM_IDS[primitive]
    try:
        result = fn(*args, **kwargs)
    except (ValueError, TypeError, OverflowError) as exc:
        record_run(system_id, "degraded", detail=f"{primitive} evaluation rejected")
        raise HTTPException(422, str(exc)) from exc
    record_run(system_id, "healthy", detail=f"{primitive} evaluated")
    return result


@router.get("/systems-status")
def get_systems_status(actor: Annotated[dict, Depends(require_research_read)]):
    return _respond(systems_status(), actor)


@router.post("/venue-intelligence")
def post_venue_intelligence(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    result = _evaluate(
        "venue_intelligence", evaluate_venue_intelligence,
        payload.get("venues"),
        max_quote_age_seconds=payload.get("max_quote_age_seconds", 60.0))
    return _respond(result, actor)


@router.post("/capacity")
def post_capacity(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    result = _evaluate(
        "capacity", evaluate_capacity, payload.get("positions", []),
        payload.get("participation_rate", 0.10),
        payload.get("stress_volume_haircut", 0.50),
        payload.get("crowding_exit_days", 5.0))
    return _respond(result, actor)


@router.post("/model-deployment-gate")
def post_model_deployment_gate(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    result = _evaluate(
        "model_deployment", evaluate_safe_model_deployment,
        payload.get("metrics", {}))
    return _respond(result, actor)
