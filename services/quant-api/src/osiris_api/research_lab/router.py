"""Research-lab HTTP surface.

Required inputs must be supplied explicitly: an empty body used to default
its way to healthy/converged/allowed verdicts (clock offset 0, both states
{}, no required secrets, draft->backtest). Missing fields are a 422, and
invalid caller input is a 422, never a 500 or a silent allow.
"""
from fastapi import APIRouter, Body, HTTPException
from typing import Any
from . import (reconcile, registry, shadow, lineage, liquidity, signals, drift,
               risk, tca, attribution, command,
               capital, lifecycle, clock, quality, secrets, iam, deploy, compliance)

router = APIRouter(prefix="/research-lab", tags=["research-lab"])
_reg = registry.ExperimentRegistry()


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


@router.post("/reconcile/diff")
def r_diff(p: dict[str, Any] = Body(...)):
    _require(p, "a", "b")
    return _guarded(reconcile.diff, p["a"], p["b"])


@router.post("/experiments/record")
def r_exp(p: dict[str, Any] = Body(...)):
    _require(p, "config", "metrics")
    return _guarded(_reg.record, p["config"], p["metrics"])


@router.post("/shadow/fill")
def r_shadow(p: dict[str, Any] = Body(...)):
    _require(p, "side", "qty", "price")
    return _guarded(shadow.shadow_fill, p["side"], p["qty"], p["price"])


@router.post("/lineage/hash")
def r_lineage(p: dict[str, Any] = Body(...)):
    _require(p, "name", "inputs", "transform")
    return {"hash": _guarded(lineage.feature_hash, p["name"], p["inputs"],
                             p["transform"])}


@router.post("/liquidity/amihud")
def r_liq(p: dict[str, Any] = Body(...)):
    _require(p, "returns", "volumes")
    return {"amihud": _guarded(liquidity.amihud, p["returns"], p["volumes"])}


@router.post("/signals/vote")
def r_sig(p: dict[str, Any] = Body(...)):
    _require(p, "signals")
    return _guarded(signals.resolve, p["signals"], p.get("abstain_below", 0.0))


@router.post("/drift/psi")
def r_drift(p: dict[str, Any] = Body(...)):
    _require(p, "base", "cur")
    v = _guarded(drift.psi, p["base"], p["cur"])
    return {"psi": v, "verdict": drift.verdict(v)}


@router.post("/risk/var")
def r_var(p: dict[str, Any] = Body(...)):
    _require(p, "returns")
    c = p.get("confidence", 0.95)
    return {"var": _guarded(risk.historical_var, p["returns"], c),
            "es": _guarded(risk.historical_es, p["returns"], c)}


@router.post("/execution/tca")
def r_tca(p: dict[str, Any] = Body(...)):
    _require(p, "qty", "adv", "sigma", "price")
    return _guarded(tca.estimate, p["qty"], p["adv"], p["sigma"], p["price"])


@router.post("/portfolio/brinson")
def r_attr(p: dict[str, Any] = Body(...)):
    _require(p, "wp", "wb", "rp", "rb")
    return _guarded(attribution.brinson, p["wp"], p["wb"], p["rp"], p["rb"])


@router.get("/command/snapshot")
def r_cmd():
    return command.snapshot({"p2p": "ok", "risk": "foundation", "api": "ok"})


@router.post("/capital/risk-budget")
def r_cap(p: dict[str, Any] = Body(...)):
    _require(p, "strategies", "total_budget")
    return _guarded(capital.risk_budget, p["strategies"], p["total_budget"],
                    p.get("max_weight", 0.4))


@router.post("/strategy/transition")
def r_life(p: dict[str, Any] = Body(...)):
    _require(p, "state", "target")
    return _guarded(lifecycle.transition, p["state"], p["target"],
                    backtest_passed=p.get("backtest_passed", False),
                    risk_approved=p.get("risk_approved", False),
                    shadow_passed=p.get("shadow_passed", False),
                    approved_by=p.get("approved_by"), version=p.get("version"))


@router.post("/clock/evaluate")
def r_clock(p: dict[str, Any] = Body(...)):
    _require(p, "offset_ms")
    return clock.evaluate(p["offset_ms"], p.get("max_offset_ms", 250.0))


@router.post("/clock/sequence")
def r_clock_seq(p: dict[str, Any] = Body(...)):
    _require(p, "events")
    return clock.sequence_check(p["events"])


@router.post("/data/quality")
def r_quality(p: dict[str, Any] = Body(...)):
    _require(p, "records", "as_of")
    return quality.score(p["records"], p["as_of"],
                         p.get("max_age_seconds", 300.0),
                         require_provenance=p.get("require_provenance", False) is True)


@router.post("/secrets/audit")
def r_secrets(p: dict[str, Any] = Body(...)):
    _require(p, "env", "required")
    return secrets.audit(p["env"], p["required"])


@router.post("/iam/can")
def r_iam(p: dict[str, Any] = Body(...)):
    _require(p, "grants", "role")
    return iam.can(p["grants"], p["role"])


@router.post("/iam/authorize")
def r_iam_auth(p: dict[str, Any] = Body(...)):
    _require(p, "role", "action")
    return iam.authorize(p["role"], p["action"])


@router.post("/deploy/gate")
def r_deploy(p: dict[str, Any] = Body(...)):
    # environment and kill-switch state must be stated, not assumed:
    # defaulting to staging/armed could allow a release the caller never
    # described.
    _require(p, "current", "target", "pinned", "rollback_available",
             "environment", "kill_switch_armed")
    return deploy.gate(p["current"], p["target"], pinned=p["pinned"],
                       rollback_available=p["rollback_available"],
                       signed_release=p.get("signed_release"),
                       environment=p["environment"],
                       target_environment=p.get("target_environment"),
                       canary_passed=p.get("canary_passed"),
                       kill_switch_armed=p["kill_switch_armed"])


@router.post("/compliance/review")
def r_comp(p: dict[str, Any] = Body(...)):
    _require(p, "events")
    return compliance.review(p["events"], p.get("cancel_ratio_threshold", 0.8),
                             p.get("burst_window_s", 1.0),
                             jurisdiction=p.get("jurisdiction"))
