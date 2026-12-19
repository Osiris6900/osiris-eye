from osiris_api.research import risk, drift, tca, attribution, liquidity, signals, lineage, registry, reconcile, calendar as cal, shadow, command
from datetime import date

def test_var_es():
    r = [-0.05, -0.02, 0.01, 0.03, 0.04, -0.01, 0.02, -0.03, 0.0, 0.05]
    assert risk.historical_var(r, 0.95) >= 0
    assert risk.historical_es(r, 0.95) >= risk.historical_var(r, 0.95)

def test_stress():
    out = risk.stress_scenarios({"BTC": 100}, {"BTC": -0.1})
    assert out["scenario_pnl"] == -10.0

def test_psi():
    assert drift.psi([1,2,3,4,5], [1,2,3,4,5]) < 0.01
    assert drift.drift_verdict(0.3) == "significant"

def test_tca():
    out = tca.tca_estimate(1000, 100000, 0.02, 100)
    assert out["estimated_cost"] > 0 and not out["production_ready"]

def test_brinson():
    out = attribution.brinson({"A":0.6,"B":0.4}, {"A":0.5,"B":0.5}, {"A":0.1,"B":0.02}, {"A":0.08,"B":0.05})
    assert abs(out["total_active"] - (out["allocation"]+out["selection"]+out["interaction"])) < 1e-9

def test_liquidity():
    assert liquidity.amihud([0.01,0.02],[100,200]) > 0

def test_signals():
    out = signals.resolve([{"direction":1,"confidence":0.8},{"direction":-1,"confidence":0.2}])
    assert out["action"] == "buy"

def test_lineage():
    h = lineage.feature_hash("f", {"x":1}, "log")
    assert len(h) == 64

def test_registry():
    reg = registry.ExperimentRegistry()
    r = reg.record({"lr":0.1}, {"sharpe":1.2})
    assert reg.get(r["experiment_id"])["metrics"]["sharpe"] == 1.2

def test_reconcile():
    assert reconcile.diff({"a":1},{"a":2})["conflict"] == ["a"]
    g = reconcile.ReplayGuard()
    assert g.admit("m1") and not g.admit("m1")

def test_calendar():
    assert cal.next_business_day(date(2026,12,18), set()).weekday() < 5

def test_shadow():
    out = shadow.shadow_fill("buy", 1, 100)
    assert out["fill_price"] > 100 and not out["routed"]

def test_command():
    assert command.snapshot({"a":"ok","b":"degraded"})["degraded"] == 1
