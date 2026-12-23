"""RBAC-gated evaluation routes for systems 9/10/16/17 (slice D).

Mounted under ``/api/v1/intelligence/systems-d/`` so the shared-token
middleware exemption and control-plane role gate apply exactly as for
systems-a: ``research-read`` is required, a ``viewer`` token gets 403
(before any payload validation, since the auth dependency runs before
the handler), anonymous 401, unconfigured RBAC 503.  All evaluations
are over caller-supplied snapshots and are paper/research only;
nothing routes an order, reads a licensed feed, or authorises live
trading (``live_trading_authorized`` stays False in every response).
"""
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .advanced_intelligence import require_research_read
from .research_lab import (
    execution_schedule,
    liquidity_score,
    order_book_analytics,
    walk_forward,
)

router = APIRouter(prefix="/api/v1/intelligence/systems-d",
                   tags=["Systems D research evaluations"])


def _strict(payload: dict[str, Any], required: set[str],
            optional: set[str] = frozenset()) -> None:
    keys = set(payload)
    if keys - required - set(optional):
        raise HTTPException(
            422, f"unknown fields: {sorted(keys - required - set(optional))}")
    if required - keys:
        raise HTTPException(
            422, f"missing fields: {sorted(required - keys)}")


def _evaluate(fn: Callable[[dict[str, Any]], dict],
              payload: dict[str, Any], actor: dict) -> JSONResponse:
    try:
        result = fn(payload)
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return JSONResponse(content={**result, "role": actor["role"]},
                        headers={"Cache-Control": "no-store"})


@router.post("/order-book")  # system 9
def post_order_book(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    def run(body):
        _strict(body, {"bids", "asks"}, {"trade_quantity"})
        return order_book_analytics.evaluate_order_book(
            body["bids"], body["asks"],
            trade_quantity=body.get("trade_quantity"))
    return _evaluate(run, payload, actor)


@router.post("/execution-schedule")  # system 10
def post_execution_schedule(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    def run(body):
        _strict(body, {"total_quantity", "interval_volumes"},
                {"strategy", "max_participation_rate"})
        return execution_schedule.plan_execution_schedule(
            body["total_quantity"], body["interval_volumes"],
            strategy=body.get("strategy", "vwap"),
            max_participation_rate=body.get("max_participation_rate"))
    return _evaluate(run, payload, actor)


@router.post("/liquidity")  # system 16
def post_liquidity(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    def run(body):
        _strict(body, {"observations", "order_value"},
                {"max_participation_rate", "as_of_ms", "max_age_ms"})
        kwargs = {}
        for field in ("max_participation_rate", "as_of_ms", "max_age_ms"):
            if field in body:
                kwargs[field] = body[field]
        return liquidity_score.evaluate_liquidity(
            body["observations"], order_value=body["order_value"], **kwargs)
    return _evaluate(run, payload, actor)


@router.post("/walk-forward")  # system 17
def post_walk_forward(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    def run(body):
        _strict(body, {"n_observations", "train_size", "test_size"},
                {"purge", "embargo", "mode", "step",
                 "train_scores", "test_scores"})
        plan = walk_forward.plan_walk_forward(
            body["n_observations"], train_size=body["train_size"],
            test_size=body["test_size"], purge=body.get("purge", 0),
            embargo=body.get("embargo", 0),
            mode=body.get("mode", "expanding"), step=body.get("step"))
        if ("train_scores" in body) != ("test_scores" in body):
            raise ValueError(
                "train_scores and test_scores must be supplied together")
        if "train_scores" in body:
            plan["score_decay"] = walk_forward.evaluate_score_decay(
                body["train_scores"], body["test_scores"])
        return plan
    return _evaluate(run, payload, actor)
