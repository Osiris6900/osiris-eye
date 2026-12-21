"""Regression tests: #386 calendar, #392 lineage, #397 reconcile,
#399 command centre, #400 experiment registry."""
import json
from datetime import date

import pytest

from osiris_api.prod_services import (
    calendar_service, command_service, experiment_service, lineage_service,
    reconcile_service)
from osiris_api.research_lab import calendar as cal, command, lineage, reconcile, registry


def test_registry_immutable_and_copy_isolated():
    reg = registry.ExperimentRegistry()
    out = reg.record({"lr": 0.1}, {"sharpe": 1.2})
    again = reg.record({"lr": 0.1}, {"sharpe": 1.2})
    assert again["already_recorded"] is True
    assert again["experiment_id"] == out["experiment_id"]
    with pytest.raises(ValueError):
        reg.record({"lr": 0.1}, {"sharpe": 9.9})
    leaked = reg.get(out["experiment_id"])
    leaked["metrics"]["sharpe"] = -1
    assert reg.get(out["experiment_id"])["metrics"]["sharpe"] == 1.2
    with pytest.raises(ValueError):
        reg.record({}, {"sharpe": 1.0})


def test_prod_registry_immutable_atomic_and_corrupt_fails_closed(tmp_path):
    path = tmp_path / "exp.json"
    reg = experiment_service.ProductionExperimentRegistry(str(path))
    out = reg.record({"lr": 0.1}, {"sharpe": 1.2}, "op")
    assert reg.record({"lr": 0.1}, {"sharpe": 1.2}, "op")["already_recorded"]
    with pytest.raises(ValueError):
        reg.record({"lr": 0.1}, {"sharpe": 2.0}, "op")
    with pytest.raises(ValueError):
        reg.record({"lr": 0.2}, {"sharpe": 1.0}, "")
    reloaded = experiment_service.ProductionExperimentRegistry(str(path))
    assert reloaded.get(out["experiment_id"])["metrics"] == {"sharpe": 1.2}
    assert not (tmp_path / "exp.json.tmp").exists()
    path.write_text("{not json")
    with pytest.raises(ValueError):
        experiment_service.ProductionExperimentRegistry(str(path))
    path.write_text(json.dumps([1, 2]))
    with pytest.raises(ValueError):
        experiment_service.ProductionExperimentRegistry(str(path))


def test_lineage_validation_and_determinism():
    assert lineage.feature_hash("f", {"x": 1}, "log") == \
        lineage.feature_hash("f", {"x": 1}, "log")
    assert lineage.feature_hash("f", {"x": 1}, "log") != \
        lineage.feature_hash("f", {"x": 2}, "log")
    for bad in [("", {}, "log"), ("f", {}, ""), ("f", [], "log")]:
        with pytest.raises(ValueError):
            lineage.feature_hash(*bad)
    with pytest.raises(ValueError):
        lineage_service.feature_lineage("f", {}, "log", version=0)
    with pytest.raises(ValueError):
        lineage_service.feature_lineage("f", {}, "log", version=True)
    assert lineage_service.feature_lineage("f", {}, "log", 2)["version"] == 2


def test_reconcile_convergence_and_audit_hash_binds_states():
    same = reconcile.diff({"a": 1}, {"a": 1})
    assert same["converged"] is True and same["keys_compared"] == 1
    diff = reconcile.diff({"a": 1, "b": 2}, {"a": 9, "c": 3})
    assert diff["converged"] is False
    assert diff["only_a"] == ["b"] and diff["only_b"] == ["c"]
    assert diff["conflict"] == ["a"]
    # Same diff shape, different states -> different audit hashes.
    h1 = reconcile_service.reconcile({"a": 1}, {"a": 2}, "op")["audit"]["hash"]
    h2 = reconcile_service.reconcile({"a": 100}, {"a": 200}, "op")["audit"]["hash"]
    assert h1 != h2
    with pytest.raises(ValueError):
        reconcile_service.reconcile({"a": 1}, {"a": 1}, "")
    guard = reconcile.ReplayGuard()
    assert guard.admit("m1") and not guard.admit("m1")
    with pytest.raises(ValueError):
        guard.admit("")


def test_command_centre_overall_status():
    out = command_service.aggregate_health(
        [{"name": "api", "status": "ok"}, {"name": "p2p", "status": "degraded"}])
    assert out["overall_status"] == "degraded"
    assert out["degraded_services"] == ["p2p"]
    assert out["live_trading_authorized"] is False
    assert command_service.aggregate_health(
        [{"name": "a", "status": "down"}])["overall_status"] == "down"
    assert command.snapshot({"a": "ok"})["overall_status"] == "healthy"
    with pytest.raises(ValueError):
        command_service.aggregate_health([])
    with pytest.raises(ValueError):
        command.snapshot({})


def test_calendar_business_days():
    # 2026-12-18 is a Friday; 2026-12-21 Monday, 2026-12-25 Friday.
    fri, mon = date(2026, 12, 18), date(2026, 12, 21)
    assert cal.next_business_day(fri, set()) == mon
    assert cal.previous_business_day(mon, set()) == fri
    assert cal.next_business_day(date(2026, 12, 24), {date(2026, 12, 25)}) == \
        date(2026, 12, 28)
    assert cal.business_days_between(fri, mon, set()) == 1
    assert cal.business_days_between(mon, fri, set()) == -1
    assert cal.business_days_between(fri, fri, set()) == 0
    assert cal.is_open(mon, set()) and not cal.is_open(date(2026, 12, 19), set())
    with pytest.raises(ValueError):
        cal.next_business_day(fri, {"2026-12-25"})
    out = calendar_service.next_open_day(fri, set(), "XNYS")
    assert out["next_open"] == "2026-12-21" and out["days_skip"] == 3
    with pytest.raises(ValueError):
        calendar_service.next_open_day(fri, set(), "")
