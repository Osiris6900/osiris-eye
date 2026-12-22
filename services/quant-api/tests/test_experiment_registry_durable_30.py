"""System 30: durable experiment registry + reproducibility."""
import pytest

from osiris_api.experiment_registry_durable import (
    DurableExperimentRegistry,
    evaluate_experiment_registry,
    fingerprint_dataset,
)

RECORD = {"experiment_id": "exp-1", "name": "momentum-v1",
          "params": {"lookback": 20, "threshold": 0.5},
          "dataset_descriptor": {"source": "fixture", "rows": 1000},
          "code_version": "abc123", "seed": 42,
          "metrics": {"sharpe": 1.25, "max_drawdown": -0.1}}


def test_durable_register_idempotent_and_immutable(tmp_path):
    path = str(tmp_path / "experiments.sqlite3")
    registry = DurableExperimentRegistry(path)
    record = registry.register(RECORD)
    assert record["idempotent_replay"] is False
    assert registry.register(RECORD)["idempotent_replay"] is True
    with pytest.raises(ValueError):  # same id, different content
        registry.register({**RECORD, "metrics": {"sharpe": 9.9}})
    reopened = DurableExperimentRegistry(path)
    assert reopened.get("exp-1")["content_hash"] == record["content_hash"]
    child = reopened.register({**RECORD, "experiment_id": "exp-2",
                               "parent_id": "exp-1"})
    assert child["parent_id"] == "exp-1"
    with pytest.raises(ValueError):  # unknown parent
        reopened.register({**RECORD, "experiment_id": "exp-3",
                           "parent_id": "nope"})


def test_reproducibility_check_reports_mismatches(tmp_path):
    registry = DurableExperimentRegistry(str(tmp_path / "exp.sqlite3"))
    registry.register(RECORD)
    rerun = {k: RECORD[k] for k in
             ("params", "dataset_descriptor", "code_version", "seed", "metrics")}
    ok = registry.verify_reproducibility("exp-1", rerun)
    assert ok["reproducible"] is True and ok["mismatches"] == []
    bad = registry.verify_reproducibility(
        "exp-1", {**rerun, "seed": 7, "metrics": {"sharpe": 1.30,
                                                  "max_drawdown": -0.1}})
    assert bad["reproducible"] is False
    assert "seed" in bad["mismatches"]
    assert any("sharpe" in m for m in bad["mismatches"])


def test_registry_fails_closed():
    assert len(fingerprint_dataset({"a": 1})) == 64
    with pytest.raises(ValueError):  # NaN metric
        evaluate_experiment_registry({"experiment": {
            **RECORD, "metrics": {"sharpe": float("nan")}}})
    with pytest.raises(ValueError):  # bool seed
        evaluate_experiment_registry({"experiment": {**RECORD, "seed": True}})
    out = evaluate_experiment_registry({"experiment": RECORD, "rerun": {
        k: RECORD[k] for k in
        ("params", "dataset_descriptor", "code_version", "seed", "metrics")}})
    assert out["reproducibility"]["reproducible"] is True
    assert out["evaluation_store"] == "in_memory_only"
