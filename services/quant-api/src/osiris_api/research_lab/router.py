from fastapi import APIRouter, Body, HTTPException
from typing import Any
from . import (reconcile, registry, shadow, lineage, liquidity, signals, drift,
               risk, tca, attribution, calendar as cal, command,
               capital, lifecycle, clock, quality, secrets, iam, deploy, compliance)
router = APIRouter(prefix="/research-lab", tags=["research-lab"])
_reg = registry.ExperimentRegistry()
@router.post("/reconcile/diff")
def r_diff(p: dict[str, Any] = Body(...)): return reconcile.diff(p.get("a", {}), p.get("b", {}))
@router.post("/experiments/record")
def r_exp(p: dict[str, Any] = Body(...)): return _reg.record(p.get("config", {}), p.get("metrics", {}))
@router.post("/shadow/fill")
def r_shadow(p: dict[str, Any] = Body(...)): return shadow.shadow_fill(p.get("side", "buy"), p.get("qty", 0), p.get("price", 0))
@router.post("/lineage/hash")
def r_lineage(p: dict[str, Any] = Body(...)): return {"hash": lineage.feature_hash(p.get("name", ""), p.get("inputs", {}), p.get("transform", ""))}
@router.post("/liquidity/amihud")
def r_liq(p: dict[str, Any] = Body(...)): return {"amihud": liquidity.amihud(p.get("returns", []), p.get("volumes", []))}
@router.post("/signals/vote")
def r_sig(p: dict[str, Any] = Body(...)): return signals.resolve(p.get("signals", []), p.get("abstain_below", 0.0))
@router.post("/drift/psi")
def r_drift(p: dict[str, Any] = Body(...)):
    v = drift.psi(p.get("base", []), p.get("cur", [])); return {"psi": v, "verdict": drift.verdict(v)}
@router.post("/risk/var")
def r_var(p: dict[str, Any] = Body(...)):
    r = p.get("returns", []); c = p.get("confidence", 0.95)
    return {"var": risk.historical_var(r, c), "es": risk.historical_es(r, c)}
@router.post("/execution/tca")
def r_tca(p: dict[str, Any] = Body(...)): return tca.estimate(p.get("qty", 0), p.get("adv", 0), p.get("sigma", 0), p.get("price", 0))
@router.post("/portfolio/brinson")
def r_attr(p: dict[str, Any] = Body(...)): return attribution.brinson(p.get("wp", {}), p.get("wb", {}), p.get("rp", {}), p.get("rb", {}))
@router.get("/command/snapshot")
def r_cmd(): return command.snapshot({"p2p": "ok", "risk": "foundation", "api": "ok"})
def _guarded(fn, *args, **kwargs):
    """Invalid caller input is a 422, never a 500 or a silent allow."""
    try:
        return fn(*args, **kwargs)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
@router.post("/capital/risk-budget")
def r_cap(p: dict[str, Any] = Body(...)): return _guarded(capital.risk_budget, p.get("strategies", []), p.get("total_budget", 0), p.get("max_weight", 0.4))
@router.post("/strategy/transition")
def r_life(p: dict[str, Any] = Body(...)): return _guarded(lifecycle.transition, p.get("state", "draft"), p.get("target", "backtest"), backtest_passed=p.get("backtest_passed", False), risk_approved=p.get("risk_approved", False), shadow_passed=p.get("shadow_passed", False), approved_by=p.get("approved_by"), version=p.get("version"))
@router.post("/clock/evaluate")
def r_clock(p: dict[str, Any] = Body(...)): return clock.evaluate(p.get("offset_ms", 0), p.get("max_offset_ms", 250.0))
@router.post("/clock/sequence")
def r_clock_seq(p: dict[str, Any] = Body(...)): return clock.sequence_check(p.get("events", []))
@router.post("/data/quality")
def r_quality(p: dict[str, Any] = Body(...)): return quality.score(p.get("records", []), p.get("as_of", ""), p.get("max_age_seconds", 300.0), require_provenance=p.get("require_provenance", False) is True)
@router.post("/secrets/audit")
def r_secrets(p: dict[str, Any] = Body(...)): return secrets.audit(p.get("env", {}), p.get("required", []))
@router.post("/iam/can")
def r_iam(p: dict[str, Any] = Body(...)): return iam.can(p.get("grants", []), p.get("role", ""))
@router.post("/iam/authorize")
def r_iam_auth(p: dict[str, Any] = Body(...)): return iam.authorize(p.get("role", ""), p.get("action", ""))
@router.post("/deploy/gate")
def r_deploy(p: dict[str, Any] = Body(...)): return deploy.gate(p.get("current", ""), p.get("target", ""), pinned=p.get("pinned", False), rollback_available=p.get("rollback_available", False), signed_release=p.get("signed_release"), environment=p.get("environment", "staging"), target_environment=p.get("target_environment"), canary_passed=p.get("canary_passed"), kill_switch_armed=p.get("kill_switch_armed", True))
@router.post("/compliance/review")
def r_comp(p: dict[str, Any] = Body(...)): return compliance.review(p.get("events", []), p.get("cancel_ratio_threshold", 0.8), p.get("burst_window_s", 1.0), jurisdiction=p.get("jurisdiction"))
