from datetime import date
from osiris_api.research_lab import reconcile, registry, shadow, lineage, liquidity, signals, drift, risk, tca, attribution, calendar as cal, command

def test_reconcile():
    assert reconcile.diff({"a":1},{"a":2})["conflict"] == ["a"]
    g = reconcile.ReplayGuard(); assert g.admit("m1") and not g.admit("m1")
def test_registry():
    r = registry.ExperimentRegistry(); out = r.record({"lr":0.1},{"sharpe":1.2})
    assert r.get(out["experiment_id"])["metrics"]["sharpe"] == 1.2
def test_shadow():
    o = shadow.shadow_fill("buy",1,100); assert o["fill_price"]>100 and not o["routed"] and not o["live_execution"]
def test_lineage():
    assert len(lineage.feature_hash("f",{"x":1},"log"))==64
def test_liquidity():
    assert liquidity.amihud([0.01,0.02],[100,200])>0
def test_signals():
    assert signals.resolve([{"direction":1,"confidence":0.8},{"direction":-1,"confidence":0.2}])["action"]=="buy"
def test_drift():
    assert drift.psi([1,2,3,4,5],[1,2,3,4,5])<0.01 and drift.verdict(0.3)=="significant"
def test_risk():
    r=[-0.05,-0.02,0.01,0.03,0.04,-0.01,0.02,-0.03,0.0,0.05]
    assert risk.historical_es(r,0.95)>=risk.historical_var(r,0.95)
def test_tca():
    assert tca.estimate(1000,100000,0.02,100)["estimated_cost"]>0
def test_brinson():
    o=attribution.brinson({"A":0.6,"B":0.4},{"A":0.5,"B":0.5},{"A":0.1,"B":0.02},{"A":0.08,"B":0.05})
    assert abs(o["total_active"]-(o["allocation"]+o["selection"]+o["interaction"]))<1e-9
def test_calendar():
    assert cal.next_business_day(date(2026,12,18),set()).weekday()<5
def test_command():
    assert command.snapshot({"a":"ok","b":"degraded"})["degraded"]==1
