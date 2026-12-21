"""Round-2 bug hunt: registry/lineage hashes must not collide distinct inputs.

json.dumps coerces int dict keys to strings, so {1: "x"} and {"1": "x"}
hashed identically and the second experiment silently vanished as
"already_recorded". Metrics {"m": True} also compared equal to {"m": 1}.
NaN config/metrics were accepted and persisted as invalid JSON.
"""
import math

import pytest

from osiris_api.prod_services import experiment_service, lineage_service
from osiris_api.research_lab import lineage, registry


def test_research_registry_rejects_non_string_config_keys():
    reg = registry.ExperimentRegistry()
    reg.record({"1": "x"}, {"m": 1})
    with pytest.raises(ValueError):
        reg.record({1: "x"}, {"m": 1})


def test_research_registry_bool_metrics_not_equal_to_int():
    reg = registry.ExperimentRegistry()
    reg.record({"lr": 0.1}, {"m": 1})
    with pytest.raises(ValueError):
        reg.record({"lr": 0.1}, {"m": True})


def test_research_registry_rejects_nan():
    reg = registry.ExperimentRegistry()
    with pytest.raises(ValueError):
        reg.record({"lr": math.nan}, {"m": 1})
    with pytest.raises(ValueError):
        reg.record({"lr": 0.1}, {"m": math.inf})


def test_prod_registry_same_collisions_rejected(tmp_path):
    reg = experiment_service.ProductionExperimentRegistry(str(tmp_path / "e.json"))
    reg.record({"1": "x"}, {"m": 1}, "op")
    with pytest.raises(ValueError):
        reg.record({1: "x"}, {"m": 1}, "op")
    with pytest.raises(ValueError):
        reg.record({"1": "x"}, {"m": True}, "op")
    with pytest.raises(ValueError):
        reg.record({"lr": math.nan}, {"m": 1}, "op")


def test_lineage_rejects_non_string_key_and_nan_inputs():
    with pytest.raises(ValueError):
        lineage.feature_hash("f", {1: "x"}, "t")
    with pytest.raises(ValueError):
        lineage_service.feature_lineage("f", {1: "x"}, "t")
    with pytest.raises(ValueError):
        lineage_service.feature_lineage("f", {"a": math.nan}, "t")
