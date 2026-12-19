from fastapi import APIRouter, Body
from typing import Any
from . import reconcile, registry, shadow, lineage, liquidity, signals, drift, risk, tca, attribution, calendar as cal, command
router = APIRouter(prefix="/research-lab", tags=["research-lab"])
_reg = registry.ExperimentRegistry()

@router.post("/reconcile/diff")
def r_diff(p: dict[str, Any] = Body(...)): return reconcile.diff(p.get("a",{}), p.get("b",{}))
@router.post("/experiments/record")
def r_exp(p: dict[str, Any] = Body(...)): return _reg.record(p.get("config",{}), p.get("metrics",{}))
@router.post("/shadow/fill")
def r_shadow(p: dict[str, Any] = Body(...)): return shadow.shadow_fill(p.get("side","buy"), p.get("qty",0), p.get("price",0))
@router.post("/lineage/hash")
def r_lineage(p: dict[str, Any] = Body(...)): return {"hash": lineage.feature_hash(p.get("name",""), p.get("inputs",{}), p.get("transform",""))}
@router.post("/liquidity/amihud")
def r_liq(p: dict[str, Any] = Body(...)): return {"amihud": liquidity.amihud(p.get("returns",[]), p.get("volumes",[]))}
@router.post("/signals/vote")
def r_sig(p: dict[str, Any] = Body(...)): return signals.resolve(p.get("signals",[]), p.get("abstain_below",0.0))
@router.post("/drift/psi")
def r_drift(p: dict[str, Any] = Body(...)):
    v = drift.psi(p.get("base",[]), p.get("cur",[])); return {"psi": v, "verdict": drift.verdict(v)}
@router.post("/risk/var")
def r_var(p: dict[str, Any] = Body(...)):
    r = p.get("returns",[]); c = p.get("confidence",0.95)
    return {"var": risk.historical_var(r,c), "es": risk.historical_es(r,c)}
@router.post("/execution/tca")
def r_tca(p: dict[str, Any] = Body(...)): return tca.estimate(p.get("qty",0),p.get("adv",0),p.get("sigma",0),p.get("price",0))
@router.post("/portfolio/brinson")
def r_attr(p: dict[str, Any] = Body(...)): return attribution.brinson(p.get("wp",{}),p.get("wb",{}),p.get("rp",{}),p.get("rb",{}))
@router.get("/command/snapshot")
def r_cmd(): return command.snapshot({"p2p":"ok","risk":"foundation","api":"ok"})
