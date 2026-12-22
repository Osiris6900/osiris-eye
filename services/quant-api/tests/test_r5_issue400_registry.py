"""#400 round-5 regressions: ID canonicalization, store seal/locking,
control-plane reseal resistance. Paper-only; nothing here authorizes
live trading, deployment or model approval."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from osiris_api.control_plane.database import Database, digest
from osiris_api.control_plane.experiments import COLLECTION, ExperimentRegistry
from osiris_api.prod_services import experiment_service
from osiris_api.research_lab import registry as research_registry

INPUTS = {"signals": [0, 1, 0], "asset_returns": [0, 0.1, -0.1],
          "cost_bps_per_unit_turnover": 10.0}


@pytest.mark.parametrize("module", [experiment_service, research_registry])
def test_experiment_id_for_rejects_coercion_collisions(module):
    # Raw json.dumps merged these distinct configs under one immutable ID.
    with pytest.raises(ValueError):
        module.experiment_id_for({1: "a"})
    with pytest.raises(ValueError):
        module.experiment_id_for({"x": (1,)})
    with pytest.raises(ValueError):
        module.experiment_id_for({"x": float("nan")})
    # IDs for valid configs are unchanged from the v2 definition.
    import hashlib
    expected = hashlib.sha256(
        json.dumps({"lr": 0.1}, sort_keys=True).encode()).hexdigest()
    assert module.experiment_id_for({"lr": 0.1}) == expected


def test_prod_store_metrics_tamper_fails_closed(tmp_path):
    path = tmp_path / "e.json"
    reg = experiment_service.ProductionExperimentRegistry(str(path))
    out = reg.record({"lr": 0.1}, {"sharpe": 1.2}, "op")
    stored = json.loads(path.read_text())
    assert "record_sha256" in stored[out["experiment_id"]]
    stored[out["experiment_id"]]["metrics"] = {"sharpe": 99.0}
    path.write_text(json.dumps(stored))
    with pytest.raises(ValueError, match="tampered"):
        experiment_service.ProductionExperimentRegistry(str(path))
    with pytest.raises(ValueError, match="tampered"):
        reg.get(out["experiment_id"])


def test_prod_store_config_swap_and_unknown_fields_fail_closed(tmp_path):
    path = tmp_path / "e.json"
    reg = experiment_service.ProductionExperimentRegistry(str(path))
    out = reg.record({"lr": 0.1}, {"sharpe": 1.2}, "op")
    stored = json.loads(path.read_text())
    stored[out["experiment_id"]]["config"] = {"lr": 9.9}
    path.write_text(json.dumps(stored))
    with pytest.raises(ValueError, match="tampered"):
        experiment_service.ProductionExperimentRegistry(str(path))
    stored[out["experiment_id"]]["config"] = {"lr": 0.1}
    stored[out["experiment_id"]]["approved"] = True
    path.write_text(json.dumps(stored))
    with pytest.raises(ValueError, match="tampered"):
        experiment_service.ProductionExperimentRegistry(str(path))


def test_prod_concurrent_writers_do_not_lose_records(tmp_path):
    path = str(tmp_path / "e.json")

    def write(i):
        # Fresh instance per writer, like the router does per request.
        return experiment_service.ProductionExperimentRegistry(path).record(
            {"lr": i / 100}, {"sharpe": 1.0}, "op")["experiment_id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(write, range(16)))
    reloaded = experiment_service.ProductionExperimentRegistry(path)
    assert sorted(reloaded.list()) == sorted(ids)
    assert len(reloaded.list()) == 16


def test_prod_failed_persist_rolls_back_memory(tmp_path, monkeypatch):
    path = tmp_path / "e.json"
    reg = experiment_service.ProductionExperimentRegistry(str(path))
    reg.record({"lr": 0.1}, {"sharpe": 1.2}, "op")

    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(reg, "_persist", boom)
    with pytest.raises(OSError):
        reg.record({"lr": 0.2}, {"sharpe": 1.0}, "op")
    monkeypatch.undo()
    assert len(reg.list()) == 1


def test_research_registry_get_refuses_mutated_record():
    reg = research_registry.ExperimentRegistry()
    out = reg.record({"lr": 0.1}, {"sharpe": 1.2})
    reg.store[out["experiment_id"]]["config"] = {"lr": 9.9}
    with pytest.raises(ValueError, match="tampered"):
        reg.get(out["experiment_id"])


def _resealed_registry(tmp_path, mutate):
    registry = ExperimentRegistry(
        Database(str(tmp_path / "cp.db")),
        clock=lambda: datetime(2026, 11, 12, tzinfo=UTC))
    registry.run("experiment-a", "alice", INPUTS)
    item = registry.db.get(COLLECTION, "experiment-a")
    mutate(item["value"])
    # Attacker recomputes the receipt seal after editing.
    item["value"]["receipt_sha256"] = digest(
        {k: v for k, v in item["value"].items() if k != "receipt_sha256"})
    with registry.db.transaction() as conn:
        conn.execute(
            "UPDATE cp_documents SET body=? WHERE collection=? AND id=?",
            (json.dumps(item["value"]), COLLECTION, "experiment-a"))
    return registry


@pytest.mark.parametrize("mutate", [
    lambda v: v.update(requester="mallory"),          # fingerprint binds actor
    lambda v: v.update(status="approved_for_live"),   # status is pinned
    lambda v: v.update(created_at="2026-11-12T00:00:00"),  # naive timestamp
    lambda v: v["manifest"].update(data_provenance="licensed_vendor"),
    lambda v: v.update(extra_field=True),
    lambda v: v["inputs"].update(broker_credentials="x"),
])
def test_control_plane_resealed_record_still_refused(tmp_path, mutate):
    registry = _resealed_registry(tmp_path, mutate)
    with pytest.raises(ValueError, match="experiment_record_tampered"):
        registry.get("experiment-a")
    with pytest.raises(ValueError, match="experiment_record_tampered"):
        registry.list()
