"""RBAC-gated evaluation routes for systems 50/51/57/58 (batch F).

Mounted under ``/api/v1/intelligence/systems-f/`` so the shared-token
middleware exemption and control-plane role gate apply exactly as for
systems-a: ``research-read`` is required, a ``viewer`` token gets 403
(before any payload validation, since the auth dependency runs before
the handler), anonymous 401, unconfigured RBAC 503. All evaluations
are over caller-supplied snapshots and are paper/research only:
nothing is paged, executed, certified, or authorized for live trading.
"""
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .advanced_intelligence import require_research_read
from .causal_adversarial_engine import evaluate_causal_adversarial
from .command_centre_ops import evaluate_command_centre_ops
from .invariant_spec_engine import evaluate_invariant_spec
from .sre_slo_engine import evaluate_sre_slo

router = APIRouter(prefix="/api/v1/intelligence/systems-f",
                   tags=["Systems F research evaluations"])


def _evaluate(fn: Callable[[Any], dict], payload: Any,
              actor: dict) -> JSONResponse:
    try:
        result = fn(payload)
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return JSONResponse(content={**result, "role": actor["role"]},
                        headers={"Cache-Control": "no-store"})


@router.post("/command-centre/triage")  # system 50
def post_command_centre_triage(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_command_centre_ops, payload, actor)


@router.post("/sre/slo")  # system 51
def post_sre_slo(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_sre_slo, payload, actor)


@router.post("/causal-adversarial/evaluate")  # system 57
def post_causal_adversarial(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_causal_adversarial, payload, actor)


@router.post("/invariants/check")  # system 58
def post_invariant_spec(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_invariant_spec, payload, actor)
