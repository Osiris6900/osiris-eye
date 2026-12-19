from osiris_api.prod_services import (experiment_service, command_service, reconcile_service,
    liquidity_service, attribution_service, shadow_service, drift_service,
    lineage_service, signal_service, tca_service, stress_service, calendar_service)
from datetime import date
def test_experiment(): r = experiment_service.ProductionExperimentRegistry("/tmp/test_exp.json"); out = r.record({"lr":0.1},{"sharpe":1.2},"test"); assert "experiment_id" in out
def test_command(): assert command_service.aggregate_health([{"status":"ok"}])["healthy"] == 1
def test_reconcile(): assert "audit" in reconcile_service.reconcile({"a":1},{"b":2},"test")
def test_liquidity(): assert liquidity_service.amihud_with_cache([0.01],[100])["amihud"] > 0
def test_attribution(): assert attribution_service.brinson_multi_period([{"wp":{"A":1},"wb":{"A":1},"rp":{"A":0.1},"rb":{"A":0.1}}])["periods"] == 1
def test_shadow(): assert shadow_service.shadow_with_book("buy", 1, {"asks":[100],"bids":[99]})["routed"] == False
def test_drift(): assert drift_service.psi_alert([1,2,3],[1,2,3])["alert"] == False
def test_lineage(): assert len(lineage_service.feature_lineage("f",{},"log",1)["hash"]) == 64
def test_signal(): assert signal_service.route_signals([{"direction":1,"confidence":1}],"s1")["action"] == "buy"
def test_tca(): assert tca_service.tca_calibrated(1000, 100000, 0.02)["impact_bps"] > 0
def test_stress(): assert stress_service.stress_scenarios({"A":100},{"crash":{"A":-0.1}})["scenarios"]["crash"]["pnl"] == -10
def test_calendar(): assert calendar_service.next_open_day(date(2026,12,18), set(), "XNYS")["days_skip"] >= 1
