"""Team C sweep regressions: #392/#393/#400 fail-open gaps.

PAPER-ONLY. No OOS/reviewer/holdout claim is made by these tests.
"""
import pytest

from osiris_api.experiment_registry_durable import DurableExperimentRegistry
from osiris_api.feature_store_online import OnlineFeatureStore, evaluate_feature_store
from osiris_api.model_drift_monitor import ProductionDriftMonitor, evaluate_drift


def test_392_fail_on_missing_reaches_online_read():
    with pytest.raises(ValueError):
        evaluate_feature_store({
            "definitions": [{"feature": "f"}], "rows": [],
            "features": ["f"], "entity": "E", "as_of_ms": 100,
            "fail_on_missing": True})
    store = OnlineFeatureStore()
    store.register_feature("f", max_staleness_ms=10)
    store.put("E", "f", 1.0, event_time_ms=1, ingestion_time_ms=1)
    with pytest.raises(ValueError):
        store.online_latest("E", ["f"], now_ms=10_000, fail_on_missing=True)


def test_392_malformed_rows_and_source_not_laundered():
    with pytest.raises(ValueError):
        evaluate_feature_store({
            "definitions": [{"feature": "f"}], "rows": 0,
            "features": ["f"], "entity": "E", "as_of_ms": 100})
    store = OnlineFeatureStore()
    store.register_feature("f", source="defsrc")
    with pytest.raises(ValueError):
        store.put("E", "f", 1.0, event_time_ms=1, ingestion_time_ms=1,
                  source="")


def _quarantined():
    monitor = ProductionDriftMonitor(breaches_to_quarantine=1)
    monitor.register_model("m1")
    monitor.ingest_batch("m1", {
        "baseline": [float(i) for i in range(50)],
        "current": [float(i + 1000) for i in range(50)]})
    assert monitor.serving_gate("m1")["serving_allowed"] is False
    return monitor


def test_393_failed_release_persist_keeps_quarantine():
    monitor = _quarantined()

    def boom(state):
        raise OSError("disk full")

    monitor._persist = boom
    with pytest.raises(OSError):
        monitor.release_quarantine("m1", actor="a", reason="r")
    gate = monitor.serving_gate("m1")
    assert gate["serving_allowed"] is False
    assert gate["status"] == "quarantined"


def test_393_failed_ingest_persist_keeps_prior_state():
    monitor = ProductionDriftMonitor(breaches_to_quarantine=1)
    monitor.register_model("m1")
    monitor._persist = lambda state: (_ for _ in ()).throw(OSError("disk"))
    with pytest.raises(OSError):
        monitor.ingest_batch("m1", {
            "baseline": [float(i) for i in range(50)],
            "current": [float(i + 1000) for i in range(50)]})
    gate = monitor.serving_gate("m1")
    assert gate["status"] == "ok"  # unchanged: disk never recorded a breach


def test_393_falsy_calibration_ref_not_laundered():
    payload = {"baseline": [float(i) for i in range(50)],
               "current": [float(i) for i in range(50)],
               "calibration_evidence_ref": []}
    with pytest.raises(ValueError):
        evaluate_drift(payload)
    payload["calibration_evidence_ref"] = "cal-1"
    assert evaluate_drift(payload)["thresholds_calibrated"] is True


def _register(reg, metrics, status="completed"):
    return reg.register({
        "experiment_id": "e1", "name": "n", "params": {},
        "dataset_descriptor": {"a": 1}, "code_version": "v1", "seed": 1,
        "metrics": metrics, "status": status})


def test_400_duplicate_metric_after_trimming_rejected():
    reg = DurableExperimentRegistry(":memory:")
    with pytest.raises(ValueError):
        _register(reg, {"acc": 0.5, " acc ": 0.9})


def test_400_transition_metrics_duplicate_rejected_and_terminal_immutable(tmp_path):
    path = str(tmp_path / "exp.db")
    a, b = DurableExperimentRegistry(path), DurableExperimentRegistry(path)
    _register(a, {}, status="running")
    with pytest.raises(ValueError):
        a.transition_status("e1", "completed",
                            metrics={"acc": 0.5, " acc ": 0.9})
    a.transition_status("e1", "completed", metrics={"acc": 0.5})
    with pytest.raises(ValueError):
        b.transition_status("e1", "failed", metrics={"acc": 0.1})
    assert a.get("e1")["metrics"] == {"acc": 0.5}
    assert a.get("e1")["live_trading_authorized"] is False
