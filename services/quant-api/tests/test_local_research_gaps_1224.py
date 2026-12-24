"""Local research_lab fail-closed sweep (2026-12-24), paper-only.

Covers gaps found outside the paper/data/calendar/TCA/attribution/
liquidity files: tenancy audit-log truncation/type strictness and
huge-int crashes, experiment-registry seal stripping/laundering and
legacy-migration resealing, durable-store namespace/key validation
and strict-JSON payloads, and strategy-registry unhashable-id
denials (audited, not crashes).
"""
import copy

import pytest

from osiris_api.research_lab import registry as registry_module
from osiris_api.research_lab.durable_store import (
    DurableExperimentRegistry, DurableReplayGuard, DurableResearchStore)
from osiris_api.research_lab.registry import ExperimentRegistry
from osiris_api.research_lab.strategy_registry import StrategyRegistry
from osiris_api.research_lab.tenancy import TenantGuard

ART = "a" * 64
T = "2026-12-24T01:00:00Z"


# --- tenancy ---------------------------------------------------------

def _guard():
    guard = TenantGuard()
    assert guard.register("acme", {"cpu": 10})["pass"]
    assert guard.consume("acme", "cpu", 1)["allowed"]
    assert not guard.authorize("acme", "globex")["allowed"]
    return guard


def test_tenancy_empty_and_tail_truncated_audit_log_not_clean():
    guard = _guard()
    assert guard.verify_audit_log()["pass"]
    empty = guard.verify_audit_log([])
    assert empty["pass"] is False and empty["truncated"] is True
    assert TenantGuard().verify_audit_log()["pass"] is False
    # Dropping the most recent (denied) entry must be flagged, not
    # verify as a complete log.
    tail = guard.verify_audit_log(guard.audit_log[:-1])
    assert tail["truncated"] is True
    head = guard.verify_audit_log(guard.audit_log[1:])
    assert head["truncated"] is True


def test_tenancy_audit_log_strict_entry_types():
    guard = _guard()
    rows = copy.deepcopy(guard.audit_log)
    rows[0]["seq"] = True  # True == 1 must not pass as seq 1
    for i, row in enumerate(rows):
        if i:
            row["prev_hash"] = rows[i - 1]["entry_hash"]
        row["entry_hash"] = TenantGuard._entry_hash(row)
    assert guard.verify_audit_log(rows)["pass"] is False


def test_tenancy_huge_int_quota_and_amount_deny_not_crash():
    assert TenantGuard().register(
        "acme", {"cpu": 10 ** 400})["pass"] is False
    guard = _guard()
    out = guard.consume("acme", "cpu", 10 ** 400)
    assert out["allowed"] is False and out["reason"] == "invalid_amount"
    # Quota untouched by the denied charge.
    assert guard.consume("acme", "cpu", 9)["allowed"]


def test_tenancy_scoped_key_dot_segment_and_length():
    guard = _guard()
    for bad in ("a/./b", "a/.", "a/b/", "x" * 513):
        with pytest.raises(ValueError):
            guard.scoped_key("acme", bad)
        assert guard.parse_scoped_key(
            "acme", f"acme:{bad}")["allowed"] is False
    assert guard.scoped_key("acme", "reports/q1.json") == \
        "acme:reports/q1.json"


# --- experiment registry ----------------------------------------------

def test_registry_stripped_seal_refused_and_not_laundered():
    reg = ExperimentRegistry()
    out = reg.record({"lr": 0.1}, {"sharpe": 1.2})
    eid = out["experiment_id"]
    reg.store[eid]["metrics"]["sharpe"] = 99.0
    del reg.store[eid]["record_sha256"]
    with pytest.raises(ValueError, match="tampered"):
        reg.get(eid)
    # Re-recording the mutated metrics must not reseal/launder them.
    with pytest.raises(ValueError, match="tampered"):
        reg.record({"lr": 0.1}, {"sharpe": 99.0})
    assert "record_sha256" not in reg.store[eid]


def test_registry_sealed_legacy_migration_reseals_under_full_id():
    cfg = {"lr": 0.1}
    eid = registry_module.experiment_id_for(cfg)
    legacy = eid[:16]
    reg = ExperimentRegistry()
    record = {"config": cfg, "metrics": {"sharpe": 1.2},
              "recorded_at": 1.0}
    record["record_sha256"] = registry_module._record_seal(legacy, record)
    reg.store[legacy] = record
    out = reg.record(cfg, {"sharpe": 1.2})
    assert out["experiment_id"] == eid and out["already_recorded"] is True
    # Previously the legacy-key seal was carried over and get() then
    # refused the migrated record as tampered.
    assert reg.get(eid)["metrics"] == {"sharpe": 1.2}
    assert reg.get(legacy)["metrics"] == {"sharpe": 1.2}


def test_registry_tampered_sealed_legacy_refused():
    cfg = {"lr": 0.1}
    eid = registry_module.experiment_id_for(cfg)
    legacy = eid[:16]
    reg = ExperimentRegistry()
    record = {"config": cfg, "metrics": {"sharpe": 1.2},
              "recorded_at": 1.0}
    record["record_sha256"] = registry_module._record_seal(legacy, record)
    record["metrics"] = {"sharpe": 99.0}  # mutate after sealing
    reg.store[legacy] = record
    with pytest.raises(ValueError, match="tampered"):
        reg.record(cfg, {"sharpe": 99.0})


def test_registry_huge_int_rejected_cleanly():
    with pytest.raises(ValueError, match="too large"):
        ExperimentRegistry().record({"a": 10 ** 5000}, {"m": 1})


# --- durable store ------------------------------------------------------

def test_durable_append_validates_namespace_and_key():
    store = DurableResearchStore(":memory:")
    for namespace, key in ((123, "k"), ("ns", 123), ("a\x00b", "c"),
                           ("a", "b\x00c"), (" ns", "k"), ("ns", "k "),
                           ("x" * 129, "k"), ("ns", "k" * 513)):
        with pytest.raises(ValueError,
                           match="durable_namespace_and_key_required"):
            store.append(namespace, key, {"v": 1})
    assert store.append("ns", "k", {"v": 1})["seq"] == 1


def test_durable_payload_strict_json():
    store = DurableResearchStore(":memory:")
    with pytest.raises(ValueError, match="JSON data"):
        store.append("ns", "k", {"v": (1, 2)})  # tuple is not JSON
    with pytest.raises(ValueError, match="too large"):
        store.append("ns", "k", {"v": 10 ** 5000})
    assert store.append("ns", "k", {"v": [1, 2]})["seq"] == 1


def test_durable_malformed_payloads_fail_closed_on_load():
    store = DurableResearchStore(":memory:")
    store.append("replay_guard", "k", {"not_msg_id": 1})
    with pytest.raises(ValueError, match="tampered"):
        DurableReplayGuard(store)

    store = DurableResearchStore(":memory:")
    store.append("experiments", "k", {"experiment_id": 123,
                                      "record": {}})
    with pytest.raises(ValueError, match="tampered"):
        DurableExperimentRegistry(store)


def test_durable_legacy_experiment_not_resurrected_on_reload():
    store = DurableResearchStore(":memory:")
    cfg = {"lr": 0.1}
    eid = registry_module.experiment_id_for(cfg)
    legacy_record = {"config": cfg, "metrics": {"sharpe": 1.2},
                     "recorded_at": 1.0}
    store.append("experiments", eid[:16],
                 {"experiment_id": eid[:16], "record": legacy_record,
                  "live_trading_authorized": False}, unique_key=True)
    registry = DurableExperimentRegistry(store)
    out = registry.record(cfg, {"sharpe": 1.2})  # migrates to full ID
    assert out["experiment_id"] == eid
    restarted = DurableExperimentRegistry(store)
    assert set(restarted.store_dict) == {eid}
    assert restarted.get(eid)["metrics"] == {"sharpe": 1.2}


# --- strategy registry --------------------------------------------------

def test_strategy_unhashable_ids_denied_and_audited_not_crash():
    reg = StrategyRegistry()
    out = reg.transition(["x"], "1.0.0", "backtest",
                         actor="alice", at=T)
    assert out["allowed"] is False and out["reason"] == "not_registered"
    out = reg.rollback("alpha", ["1.0.0"], actor="alice",
                       approved_by="bob", reason="r", at=T)
    assert out["allowed"] is False
    assert len(reg.audit_log()) == 2  # both denials audited
    assert reg.verify_audit(reg.audit_log())["valid"] is True


def test_strategy_verify_audit_bool_seq_rejected():
    reg = StrategyRegistry()
    reg.register("alpha", "1.0.0", artifact_sha256=ART,
                 registered_by="alice", at=T)
    reg.register("alpha", "2.0.0", artifact_sha256=ART,
                 registered_by="alice", at=T)
    rows = reg.audit_log()
    rows[1]["seq"] = True  # True == 1
    from osiris_api.research_lab.strategy_registry import _entry_hash
    rows[1]["entry_hash"] = _entry_hash(rows[1])
    assert reg.verify_audit(rows)["valid"] is False
