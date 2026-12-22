"""RBAC-gated evaluation routes for systems 13/15/20/26/28/29/30.

Mounted under ``/api/v1/intelligence/systems-a/`` so the shared-token
middleware exemption and control-plane role gate apply exactly as for
the systems-status dashboard: ``research-read`` is required, a
``viewer`` token gets 403 (before any payload validation, since the
auth dependency runs before the handler), anonymous 401, unconfigured
RBAC 503. All evaluations are over caller-supplied snapshots and are
paper/research only; nothing routes an order or deploys a model.
"""
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .advanced_intelligence import require_research_read
from .experiment_registry_durable import evaluate_experiment_registry
from .factor_alpha_research import evaluate_factor_alpha
from .feature_store_online import evaluate_feature_store
from .model_drift_monitor import evaluate_drift
from .portfolio_optimization import optimize_portfolio
from .research_agent_runtime import run_research_plan
from .stress_testing import stress_portfolio

router = APIRouter(prefix="/api/v1/intelligence/systems-a",
                   tags=["Systems A research evaluations"])


def _evaluate(fn: Callable[[Any], dict], payload: Any, actor: dict) -> JSONResponse:
    try:
        result = fn(payload)
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return JSONResponse(content={**result, "role": actor["role"]},
                        headers={"Cache-Control": "no-store"})


@router.post("/portfolio-optimization")  # system 13
def post_portfolio_optimization(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(optimize_portfolio, payload, actor)


@router.post("/stress-testing")  # system 15
def post_stress_testing(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(stress_portfolio, payload, actor)


@router.post("/factor-alpha")  # system 20
def post_factor_alpha(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_factor_alpha, payload, actor)


@router.post("/research-agents/run")  # system 26
def post_research_agents(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(run_research_plan, payload, actor)


@router.post("/feature-store/evaluate")  # system 28
def post_feature_store(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_feature_store, payload, actor)


@router.post("/model-drift/evaluate")  # system 29
def post_model_drift(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_drift, payload, actor)


@router.post("/experiment-registry/evaluate")  # system 30
def post_experiment_registry(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_experiment_registry, payload, actor)
