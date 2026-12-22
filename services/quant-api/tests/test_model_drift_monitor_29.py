"""System 29: production drift monitoring + quarantine."""
import pytest

from osiris_api.model_drift_monitor import ProductionDriftMonitor, evaluate_drift

BASELINE = [i / 100.0 for i in range(100)]
SHIFTED = [1.0 + i / 100.0 for i in range(100)]


def test_drift_statistics_and_labels():
    calm = evaluate_drift({"baseline": BASELINE, "current": list(BASELINE)})
    assert calm["status"] == "ok" and calm["psi"] == pytest.approx(0.0, abs=1e-9)
    assert calm["thresholds_calibrated"] is False
    drifted = evaluate_drift({"baseline": BASELINE, "current": SHIFTED})
    assert drifted["status"] == "quarantine"
    assert drifted["ks_statistic"] == pytest.approx(1.0)
    assert drifted["live_trading_authorized"] is False


def test_monitor_quarantine_is_sticky_and_release_explicit(tmp_path):
    monitor = ProductionDriftMonitor(str(tmp_path / "drift.sqlite3"),
                                     breaches_to_quarantine=2)
    assert monitor.serving_gate("unknown")["serving_allowed"] is False
    monitor.register_model("m1")
    first = monitor.ingest_batch("m1", {"baseline": BASELINE, "current": SHIFTED})
    assert first["model"]["status"] == "warn"
    second = monitor.ingest_batch("m1", {"baseline": BASELINE, "current": SHIFTED})
    assert second["model"]["status"] == "quarantined"
    assert monitor.serving_gate("m1")["serving_allowed"] is False
    # A clean batch never auto-releases quarantine.
    monitor.ingest_batch("m1", {"baseline": BASELINE, "current": list(BASELINE)})
    assert monitor.serving_gate("m1")["serving_allowed"] is False
    # Durable across reopen, then explicit release.
    reopened = ProductionDriftMonitor(str(tmp_path / "drift.sqlite3"))
    assert reopened.serving_gate("m1")["serving_allowed"] is False
    released = reopened.release_quarantine("m1", actor="risk_officer",
                                           reason="retrained and reviewed")
    assert released["model"]["status"] == "warn"
    assert reopened.serving_gate("m1")["serving_allowed"] is True


def test_drift_fails_closed():
    with pytest.raises(ValueError):  # constant baseline
        evaluate_drift({"baseline": [1.0] * 50, "current": BASELINE})
    with pytest.raises(ValueError):  # bool in series
        evaluate_drift({"baseline": BASELINE, "current": [True] * 50})
    with pytest.raises(ValueError):  # inverted thresholds
        evaluate_drift({"baseline": BASELINE, "current": BASELINE,
                        "thresholds": {"psi_warn": 0.5, "psi_quarantine": 0.1}})
