"""RBAC-gated evaluation routes for systems 14/21/22/48.

Mounted under ``/api/v1/intelligence/dashboard/systems-b/`` so the
shared-token middleware exemption and the control-plane role gate
apply exactly as for the dedicated-systems dashboard routes:
``research-read`` is required, a ``viewer`` token gets 403 (before
any payload validation, since the auth dependency runs first),
anonymous 401, unconfigured RBAC 503.  Every endpoint is a
stateless evaluation over caller-supplied snapshots; nothing is
persisted, routed, deployed, or executed.  Paper-only:
``live_trading_authorized`` is always False.
"""
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .advanced_intelligence import require_research_read
from .anomaly_detection import evaluate_anomaly
from .monte_carlo_engine import evaluate_monte_carlo
from .portfolio_var import evaluate_portfolio_var
from .regime_engine import evaluate_regime

router = APIRouter(prefix="/api/v1/intelligence/dashboard/systems-b",
                   tags=["Systems B research evaluations 14/21/22/48"])


def _evaluate(fn: Callable[[Any], dict], payload: Any,
              actor: dict) -> JSONResponse:
    try:
        result = fn(payload)
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return JSONResponse(
        content={**result, "role": actor["role"],
                 "live_trading_authorized": False},
        headers={"Cache-Control": "no-store"})


@router.post("/portfolio-var")  # system 14
def post_portfolio_var(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    """System 14: historical/EWMA/parametric VaR+ES, component VaR."""
    return _evaluate(evaluate_portfolio_var, payload, actor)


@router.post("/regime")  # system 21
def post_regime(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    """System 21: CUSUM change-point + block regimes + transitions."""
    return _evaluate(evaluate_regime, payload, actor)


@router.post("/monte-carlo")  # system 22
def post_monte_carlo(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    """System 22: block-bootstrap / gaussian / student-t simulation."""
    return _evaluate(evaluate_monte_carlo, payload, actor)


@router.post("/anomaly")  # system 48
def post_anomaly(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    """System 48: robust/EWMA ensemble + Mahalanobis + label scoring."""
    return _evaluate(evaluate_anomaly, payload, actor)
