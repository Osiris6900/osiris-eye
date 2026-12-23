"""RBAC-gated evaluation routes for systems 25/31/46/49 (slice E).

Mounted under ``/api/v1/intelligence/systems-e/`` so the shared-token
middleware exemption and control-plane role gate apply exactly as for
systems A: ``research-read`` is required, a ``viewer`` token gets 403
(before any payload validation, since the auth dependency runs before
the handler), anonymous 401, unconfigured RBAC 503.  Every evaluation
is over a caller-supplied snapshot and is paper/research only; nothing
fetches a chain or feed, routes an order, or asserts causality.
"""
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .advanced_intelligence import require_research_read
from .event_graph_temporal import evaluate_temporal_event_graph
from .feed_latency_diagnostics import evaluate_feed_latency
from .options_chain_intelligence import evaluate_options_chain
from .shadow_divergence import evaluate_shadow_divergence

router = APIRouter(prefix="/api/v1/intelligence/systems-e",
                   tags=["Systems E research evaluations"])


def _strict(payload: dict[str, Any], required: set[str],
            optional: set[str] = frozenset()) -> None:
    keys = set(payload)
    if keys - required - set(optional):
        raise HTTPException(
            422, f"unknown fields: {sorted(keys - required - set(optional))}")
    if required - keys:
        raise HTTPException(
            422, f"missing fields: {sorted(required - keys)}")


def _respond(fn, actor: dict) -> JSONResponse:
    try:
        result = fn()
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return JSONResponse(content={**result, "role": actor["role"]},
                        headers={"Cache-Control": "no-store"})


@router.post("/options-chain/evaluate")  # system 25
def post_options_chain(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"contracts", "spot"},
            {"rate", "dividend_yield", "iv_history"})
    return _respond(lambda: evaluate_options_chain(
        payload["contracts"], spot=payload["spot"],
        rate=payload.get("rate", 0.0),
        dividend_yield=payload.get("dividend_yield", 0.0),
        iv_history=payload.get("iv_history")), actor)


@router.post("/shadow-divergence/evaluate")  # system 31
def post_shadow_divergence(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"records"}, {"tolerance_bps"})
    return _respond(lambda: evaluate_shadow_divergence(
        payload["records"],
        tolerance_bps=payload.get("tolerance_bps", 5.0)), actor)


@router.post("/feed-latency/evaluate")  # system 46
def post_feed_latency(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"samples"}, {"slo_p99_ms", "max_stale_ms"})
    return _respond(lambda: evaluate_feed_latency(
        payload["samples"],
        slo_p99_ms=payload.get("slo_p99_ms", 10.0),
        max_stale_ms=payload.get("max_stale_ms", 100.0)), actor)


@router.post("/temporal-event-graph/evaluate")  # system 49
def post_temporal_event_graph(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"events", "edges", "now"},
            {"half_life_hours", "conflict_weight_gap",
             "min_effective_weight"})
    return _respond(lambda: evaluate_temporal_event_graph(
        payload["events"], payload["edges"], now=payload["now"],
        half_life_hours=payload.get("half_life_hours", 72.0),
        conflict_weight_gap=payload.get("conflict_weight_gap", 0.3),
        min_effective_weight=payload.get("min_effective_weight", 0.05)),
        actor)
