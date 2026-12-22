"""Team2 AI sweep regressions: #400 #394 #393 #392 #391 #369.

Each test pins a gap found by auditing the existing implementations:
resealed-but-inconsistent records verifying, anonymous lineage stages,
feature precision loss, drift time-travel / stale-clean quarantine
release, negative paper equity, empty/oversized experiment records, and
mistyped frozen-lineage records. Paper-only throughout:
``live_trading_authorized`` stays False and no issue is closed by this.
"""

import copy
import hashlib
import json

import pytest

from osiris_api.control_plane.database import Database, digest
from osiris_api.control_plane.drift import ModelDriftMonitor
from osiris_api.control_plane.features import FeatureStore
from osiris_api.control_plane.models import ModelService
from osiris_api.control_plane.shadow import ShadowService
from osiris_api.model_feature_lineage import _verified_record
from osiris_api.model_oos_harness import _fold_costs
from osiris_api.prod_services.experiment_service import (
    ProductionExperimentRegistry,
)
from osiris_api.research_lab.lineage import (
    LINEAGE_STAGES,
    _stage_hash,
    build_chain,
    verify_chain,
)
from osiris_api.research_lab.registry import ExperimentRegistry
from osiris_api.signal_conflict_resolver import (
    SignalConflictLedger,
    _record_sha256,
    resolve_signal_conflicts,
    verify_audit_chain,
    verify_decision_record,
)


def _signal(strategy_id):
    return {
        "strategy_id": strategy_id,
        "model_id": "ridge-v1",
        "provenance": f"research:{strategy_id}",
        "direction": "buy",
        "confidence": "1",
        "weight": "1",
        "issued_ms": 1_000,
        "horizon_ms": 5_000,
        "expires_ms": 6_000,
    }


def _resolved_record():
    record = resolve_signal_conflicts({
        "instrument": "AAPL",
        "as_of_ms": 2_000,
        "decision_id": "d1",
        "signals": [_signal("alpha"), _signal("beta")],
    })
    assert record["resolution_outcome"] == "resolved"
    assert verify_decision_record(record)
    return record


# --- #391 signal conflict resolver -------------------------------------


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(extra_field=True),
    lambda r: r.update(policy={"max_signals": 999}),
    lambda r: r.update(orders_placed=0.0),
    lambda r: r.update(inputs_sha256="not-a-hash"),
    lambda r: r.update(refusal_reasons=[{"code": "opposing_directions"}]),
    lambda r: r.update(elected_strategy_ids=["alpha"]),
    lambda r: r.update(elected_effective_weight="999"),
    lambda r: r.update(instrument=None),
])
def test_391_resealed_inconsistent_record_rejected(mutate):
    record = copy.deepcopy(_resolved_record())
    mutate(record)
    record["record_sha256"] = _record_sha256(record)
    assert not verify_decision_record(record)


def test_391_empty_and_malformed_audit_chain_rejected():
    assert not verify_audit_chain([])["valid"]
    ledger = SignalConflictLedger()
    envelope = ledger.resolve({
        "instrument": "AAPL", "as_of_ms": 2_000, "decision_id": "d1",
        "signals": [_signal("alpha"), _signal("beta")],
    })
    assert verify_audit_chain([envelope])["valid"]
    tampered = copy.deepcopy(envelope)
    tampered["extra"] = True
    assert not verify_audit_chain([tampered])["valid"]
    tampered = copy.deepcopy(envelope)
    tampered["audit_sequence"] = True
    assert not verify_audit_chain([tampered])["valid"]


# --- #392 feature store / lineage ---------------------------------------


def test_392_verify_chain_requires_version_or_id():
    records = {stage: {"timestamp": "2026-01-01T00:00:00Z", "version": "v1"}
               for stage in LINEAGE_STAGES}
    assert verify_chain(build_chain(records)["chain"])["pass"]
    chain, previous = [], ""
    for stage in LINEAGE_STAGES:
        record = {"timestamp": "2026-01-01T00:00:00Z"}
        hashed = _stage_hash(previous, stage, record)
        chain.append({"stage": stage, "record": record,
                      "prev_hash": previous, "hash": hashed})
        previous = hashed
    verdict = verify_chain(chain)
    assert not verdict["pass"]
    assert verdict["reason"] == "missing_version_or_id"


def test_392_feature_int_precision_not_silently_rounded(tmp_path):
    store = FeatureStore(Database(str(tmp_path / "features.db")))
    with pytest.raises(ValueError, match="invalid_feature"):
        store.put("value", "BTC", 10, 10, 2**53 + 1, "a" * 64)
    # Exactly representable ints store and deduplicate idempotently.
    assert store.put("value", "BTC", 10, 10, 2**53, "a" * 64) == {
        "duplicate": False}
    assert store.put("value", "BTC", 10, 10, 2**53, "a" * 64) == {
        "duplicate": True}
    point = store.point_in_time("BTC", ["value"], 10)
    assert point["features"]["value"]["value"] == float(2**53)


# --- #393 drift monitor ---------------------------------------------------


def _drift_setup(tmp_path):
    db = Database(str(tmp_path / "drift.db"))
    store = FeatureStore(db)
    rows = [{"event_ms": i + 1, "available_ms": i + 1,
             "label_available_ms": i + 1, "features": [float(i)],
             "target": float(2 * i)} for i in range(12)]
    ModelService(db).train("model-a", rows, feature_names=["value"])
    return db, store, ModelDriftMonitor(db)


def _snapshot(store, snapshot_id, values, start_ms):
    joins = []
    for index, value in enumerate(values):
        stamp = start_ms + index
        store.put("value", "BTC", stamp, stamp, float(value),
                  hashlib.sha256(f"{snapshot_id}:{stamp}".encode()).hexdigest())
        joins.append({"entity": "BTC", "as_of_ms": stamp})
    return store.create_snapshot(
        snapshot_id, "alice", {"feature_names": ["value"], "joins": joins}
    )["snapshot"]


def _drift_request(candidate, baseline="baseline-a", evaluation=1000):
    return {
        "model_id": "model-a",
        "baseline_snapshot_id": baseline,
        "candidate_snapshot_id": candidate["snapshot_id"],
        "candidate_labels": [
            {"available_ms": row["as_of_ms"] + 1,
             "value": 2 * row["values"][0]}
            for row in candidate["rows"]],
        "evaluation_as_of_ms": evaluation,
    }


def test_393_candidate_must_postdate_baseline(tmp_path):
    _, store, monitor = _drift_setup(tmp_path)
    _snapshot(store, "baseline-a", range(8), 200)
    stale = _snapshot(store, "candidate-stale", range(8), 100)
    with pytest.raises(ValueError, match="candidate_not_after_baseline"):
        monitor.evaluate("report-stale", "alice", _drift_request(stale))


def test_393_stale_clean_snapshot_cannot_release_quarantine(tmp_path):
    _, store, monitor = _drift_setup(tmp_path)
    _snapshot(store, "baseline-a", range(8), 100)
    clean_old = _snapshot(store, "candidate-clean-old", range(8), 200)
    drifted = _snapshot(store, "candidate-drift",
                        [0, 0, 0, 0, 11, 11, 11, 11], 300)
    report = monitor.evaluate(
        "report-drift", "alice", _drift_request(drifted))["report"]
    assert report["quarantined"] is True
    # Old clean data, re-evaluated with a future claimed evaluation time.
    clean_report = monitor.evaluate(
        "report-clean-old", "alice",
        _drift_request(clean_old, evaluation=1500))["report"]
    assert not any(a["severity"] == "critical"
                   for a in clean_report["alerts"])
    with pytest.raises(ValueError, match="candidate_not_after_quarantine"):
        monitor.release_quarantine("release-1", "bob", {
            "model_id": "model-a", "clean_report_id": "report-clean-old",
            "reviewer_id": "reviewer-1", "reason": "remediated",
            "released_at_ms": 2000})
    assert monitor.quarantine("model-a") is not None


# --- #394 shadow trading --------------------------------------------------


def test_394_negative_paper_equity_rejected(tmp_path):
    service = ShadowService(Database(str(tmp_path / "shadow.db")))
    ticks = [{"event_ms": ms, "price": "100", "target": 1}
             for ms in (10, 20, 30)]
    run = service.run("r1", ticks)
    with pytest.raises(ValueError, match="aligned_paper_equity"):
        service.compare("r1", ["10000", "-5", "10000"])
    observations = [{
        "event_ms": ms, "available_ms": ms + 1,
        "equity": equity,
        "source_sha256": hashlib.sha256(f"p:{ms}".encode()).hexdigest(),
    } for ms, equity in zip(run["event_times_ms"],
                            ["10000", "-5", "10000"])]
    with pytest.raises(ValueError, match="invalid_paper_observations"):
        service.create_comparison("c1", "alice", {
            "run_id": "r1", "comparison_as_of_ms": 100,
            "paper_observations": observations})


# --- #400 experiment registry ---------------------------------------------


def test_400_empty_metrics_and_oversized_records_rejected(tmp_path):
    registry = ProductionExperimentRegistry(str(tmp_path / "exp.json"))
    with pytest.raises(ValueError, match="non-empty"):
        registry.record({"lr": 0.1}, {}, "op")
    with pytest.raises(ValueError, match="operator"):
        registry.record({"lr": 0.1}, {"sharpe": 1.0}, "op\x01")
    with pytest.raises(ValueError, match="exceeds"):
        registry.record({"blob": "x" * 300_000}, {"sharpe": 1.0}, "op")
    with pytest.raises(ValueError, match="non-empty"):
        ExperimentRegistry().record({"lr": 0.1}, {})
    ok = registry.record({"lr": 0.1}, {"sharpe": 1.0}, "op")
    assert ok["live_trading_authorized"] is False


def test_400_duplicate_keys_in_store_rejected(tmp_path):
    path = tmp_path / "exp.json"
    registry = ProductionExperimentRegistry(str(path))
    registry.record({"lr": 0.1}, {"sharpe": 1.0}, "op")
    text = path.read_text()
    # Inject a second "metrics" key into the sole record.
    path.write_text(text.replace(
        '"metrics": {', '"metrics": {"sharpe": 9.9}, "metrics": {', 1))
    with pytest.raises(ValueError, match="corrupt"):
        ProductionExperimentRegistry(str(path))


# --- #369 OOS / frozen lineage --------------------------------------------


def test_369_resealed_lineage_record_shape_enforced():
    body = {
        "schema": "osiris.frozen_model_feature_lineage.v1",
        "model_id": "model-a", "frozen_by": "alice",
        "snapshot_id": "snap-a", "snapshot_sha256": "a" * 64,
        "snapshot_dataset_sha256": "b" * 64, "feature_names": ["value"],
        "feature_policy": "latest-event-then-availability-at-as-of-v1",
        "label_gap_ms": 1,
        "label_policy": "label_available_strictly_after_decision_by_gap",
        "reserve_tail": 0, "reserved_tail_scored": False,
        "reserved_row_count": 0,
        "reserved_labels_visible_to_freezer": False,
        "blinded_holdout": False, "training_row_count": 12,
        "training_rows_sha256": "c" * 64, "labels_sha256": "d" * 64,
        "holdout_rows": 4, "ridge": 0.001, "artifact_sha256": "e" * 64,
        "request_fingerprint": "f" * 64,
        "evidence_class": "process_level_snapshot_binding",
        "independent_model_approval": False,
        "independent_leakage_review": False, "t11_accepted": False,
        "live_execution": False, "live_trading_authorized": False,
    }
    sealed = {**body, "lineage_sha256": digest(body)}
    assert _verified_record({"version": 1, "value": sealed})["model_id"] \
        == "model-a"
    for mutate in (
            lambda b: b.pop("artifact_sha256"),
            lambda b: b.update(extra=True),
            lambda b: b.update(training_row_count="12"),
            lambda b: b.update(holdout_rows=99),
            lambda b: b.update(snapshot_sha256="zz")):
        forged = copy.deepcopy(body)
        mutate(forged)
        forged["lineage_sha256"] = digest(
            {k: v for k, v in forged.items() if k != "lineage_sha256"})
        with pytest.raises(ValueError):
            _verified_record({"version": 1, "value": forged})


def test_369_fold_cost_compounding_overflow_fails_closed():
    decisions = [{"prediction": 1.0, "target": 10.0} for _ in range(400)]
    with pytest.raises(ValueError, match="unusable_cost_return"):
        _fold_costs(decisions, 0)
    # Sanity: ordinary folds still compute, paper-only flags intact.
    result = _fold_costs(
        [{"prediction": 1.0, "target": 0.01},
         {"prediction": -1.0, "target": 0.02}], 10)
    assert result["venue_calibrated"] is False
    assert json.dumps(result)
