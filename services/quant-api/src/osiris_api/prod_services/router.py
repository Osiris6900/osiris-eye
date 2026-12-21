"""Prod-services HTTP surface.

Required inputs (including operator / strategy attribution) must be
supplied explicitly: defaults used to fabricate operator="test" and
converged empty-state reconciliations. Missing/invalid input is a 422.
"""
from datetime import date

from fastapi import APIRouter, Body, HTTPException
from typing import Any
from . import (experiment_service, command_service, reconcile_service,
               liquidity_service, attribution_service, shadow_service,
               drift_service, lineage_service, signal_service, tca_service,
               stress_service, calendar_service)

router = APIRouter(prefix="/prod-services", tags=["prod-services"])


def _require(p: dict, *fields: str) -> None:
    missing = [f for f in fields if f not in p]
    if missing:
        raise HTTPException(status_code=422,
                            detail="missing_fields:" + ",".join(missing))


def _guarded(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/experiments/record")
def r_exp(p: dict[str, Any] = Body(...)):
    _require(p, "config", "metrics", "operator")
    return _guarded(
        experiment_service.ProductionExperimentRegistry().record,
        p["config"], p["metrics"], p["operator"])


@router.get("/command/health")
def r_cmd():
    return command_service.aggregate_health(
        [{"status": "ok"}, {"status": "ok"}])


@router.post("/reconcile/run")
def r_rec(p: dict[str, Any] = Body(...)):
    _require(p, "a", "b", "operator")
    return _guarded(reconcile_service.reconcile, p["a"], p["b"], p["operator"])


@router.post("/liquidity/amihud")
def r_liq(p: dict[str, Any] = Body(...)):
    _require(p, "returns", "volumes")
    return _guarded(liquidity_service.amihud_with_cache,
                    p["returns"], p["volumes"])


@router.post("/portfolio/attribution/multi")
def r_attr(p: dict[str, Any] = Body(...)):
    _require(p, "periods")
    return _guarded(attribution_service.brinson_multi_period, p["periods"])


@router.post("/shadow/fill/book")
def r_shadow(p: dict[str, Any] = Body(...)):
    _require(p, "side", "qty", "book")
    return _guarded(shadow_service.shadow_with_book,
                    p["side"], p["qty"], p["book"])


@router.post("/drift/alert")
def r_drift(p: dict[str, Any] = Body(...)):
    _require(p, "base", "cur")
    return _guarded(drift_service.psi_alert, p["base"], p["cur"],
                    p.get("threshold", 0.2))


@router.post("/lineage/hash")
def r_lin(p: dict[str, Any] = Body(...)):
    _require(p, "name", "inputs", "transform")
    return _guarded(lineage_service.feature_lineage, p["name"], p["inputs"],
                    p["transform"], p.get("version", 1))


@router.post("/signals/route")
def r_sig(p: dict[str, Any] = Body(...)):
    _require(p, "signals", "strategy_id")
    return _guarded(signal_service.route_signals, p["signals"],
                    p["strategy_id"])


@router.post("/execution/tca/estimate")
@router.post("/execution/tca/calibrated")  # legacy path; label is evidence-gated
def r_tca(p: dict[str, Any] = Body(...)):
    _require(p, "qty", "adv", "sigma")
    return _guarded(tca_service.tca_estimate, p["qty"], p["adv"], p["sigma"],
                    p.get("k", 0.5),
                    calibration_evidence=p.get("calibration_evidence"))


@router.post("/stress/scenarios")
def r_stress(p: dict[str, Any] = Body(...)):
    _require(p, "portfolio", "scenarios")
    return _guarded(stress_service.stress_scenarios, p["portfolio"],
                    p["scenarios"], p.get("loss_limit"))


@router.get("/calendar/next-open")
def r_cal():
    return calendar_service.next_open_day(date.today(), set(), "XNYS")
