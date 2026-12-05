"""Process-level tests for frozen model/feature lineage.

These bind a feature snapshot to a ridge artifact in one process. They are
not an independent leakage review, a blinded holdout, or T11 acceptance.
"""

import pytest

from osiris_api.control_plane.database import Database, digest
from osiris_api.control_plane.features import FeatureStore
from osiris_api.control_plane.models import ModelService
from osiris_api.model_feature_lineage import (
    build_training_rows,
    freeze_model_feature_lineage,
    reproduce_frozen_lineage,
    verify_frozen_lineage,
)


def _source(index: int) -> str:
    return f"{index:064x}"


def _snapshot(store: FeatureStore, *, points: int = 16, entities: tuple[str, ...] = ("BTC",)):
    joins = []
    for entity in entities:
        for index in range(points):
            as_of = 1_000 + index * 100
            store.put("x", entity, as_of, as_of, float(index), _source(index))
            joins.append({"entity": entity, "as_of_ms": as_of})
    created = store.create_snapshot(
        "snap-lineage",
        "alice",
        {"feature_names": ["x"], "joins": joins},
    )
    return created["snapshot"]


def _labels(snapshot: dict, *, gap: int = 50, withhold_tail: int = 0):
    labels = []
    rows = snapshot["rows"]
    for offset, row in enumerate(rows):
        if offset >= len(rows) - withhold_tail:
            labels.append({"withheld": True})
        else:
            labels.append(
                {"target": float(row["values"][0] + 1), "label_available_ms": row["as_of_ms"] + gap}
            )
    return labels


def _freeze(db: Database, snapshot: dict, labels: list, **overrides):
    params = {
        "snapshot": snapshot,
        "labels": labels,
        "model_id": "ridge-frozen",
        "frozen_by": "researcher",
        "holdout": 4,
        "ridge": 1e-3,
        "label_gap_ms": 1,
        "reserve_tail": 0,
    }
    params.update(overrides)
    return freeze_model_feature_lineage(db, **params)


def test_freeze_binds_snapshot_artifact_and_replay(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    store = FeatureStore(db)
    snapshot = _snapshot(store)
    labels = _labels(snapshot)
    frozen = _freeze(db, snapshot, labels)
    record = frozen["lineage"]
    assert frozen["replayed"] is False
    assert record["snapshot_sha256"] == snapshot["snapshot_sha256"]
    assert record["training_rows_sha256"] == digest(build_training_rows(snapshot, labels)["rows"])
    assert record["artifact_sha256"] == ModelService.verified_artifact(db, "ridge-frozen")["artifact_sha256"]
    assert record["blinded_holdout"] is False
    assert record["independent_model_approval"] is False
    assert record["independent_leakage_review"] is False
    assert record["t11_accepted"] is False
    assert record["live_execution"] is False
    assert record["live_trading_authorized"] is False
    assert record["evidence_class"] == "process_level_snapshot_binding"
    assert record["lineage_sha256"] == digest({k: v for k, v in record.items() if k != "lineage_sha256"})

    replay = _freeze(db, snapshot, labels)
    assert replay["replayed"] is True
    assert replay["lineage"] == record
    verified = verify_frozen_lineage(db, "ridge-frozen")
    assert verified == record
    reproduced = reproduce_frozen_lineage(
        db,
        snapshot=snapshot,
        labels=labels,
        model_id="ridge-frozen",
        frozen_by="researcher",
        holdout=4,
    )
    assert reproduced["reproduced"] is True
    assert reproduced["t11_accepted"] is False
    assert reproduced["live_execution"] is False


def test_label_known_at_decision_writes_nothing(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    snapshot = _snapshot(FeatureStore(db))
    labels = _labels(snapshot, gap=0)
    with pytest.raises(ValueError, match="label_known_before_gap"):
        _freeze(db, snapshot, labels)
    assert db.get("models", "ridge-frozen") is None
    assert db.get("model-feature-lineage", "ridge-frozen") is None


def test_label_that_overlaps_the_model_holdout_is_rejected(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    snapshot = _snapshot(FeatureStore(db))
    labels = _labels(snapshot)
    # Holdout starts at row 12 (event 2200). A training label available then leaks.
    labels[11]["label_available_ms"] = snapshot["rows"][12]["as_of_ms"]
    with pytest.raises(ValueError, match="training_label_leakage_into_holdout"):
        _freeze(db, snapshot, labels)
    assert db.get("model-feature-lineage", "ridge-frozen") is None
    assert db.get("models", "ridge-frozen") is None


def test_different_labels_conflict_and_leave_the_artifact_unchanged(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    snapshot = _snapshot(FeatureStore(db))
    labels = _labels(snapshot)
    original = _freeze(db, snapshot, labels)["lineage"]["artifact_sha256"]
    changed = [dict(label) for label in labels]
    changed[0]["target"] = 50.0
    with pytest.raises(ValueError, match="frozen_lineage_conflict"):
        _freeze(db, snapshot, changed)
    assert ModelService.verified_artifact(db, "ridge-frozen")["artifact_sha256"] == original


def test_multi_entity_snapshot_is_rejected(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    snapshot = _snapshot(FeatureStore(db), points=12, entities=("BTC", "ETH"))
    with pytest.raises(ValueError, match="single_entity_snapshot_required"):
        build_training_rows(snapshot, _labels(snapshot))


def test_withheld_reserved_tail_is_not_scored_or_blinded(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    snapshot = _snapshot(FeatureStore(db), points=18)
    labels = _labels(snapshot, withhold_tail=2)
    record = _freeze(db, snapshot, labels, reserve_tail=2)["lineage"]
    assert record["reserved_row_count"] == 2
    assert record["reserved_tail_scored"] is False
    assert record["reserved_labels_visible_to_freezer"] is False
    assert record["blinded_holdout"] is False
    assert record["training_row_count"] == 16
    assert record["t11_accepted"] is False


def test_visible_reserved_labels_are_disclosed(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    snapshot = _snapshot(FeatureStore(db), points=18)
    labels = _labels(snapshot)
    record = _freeze(db, snapshot, labels, reserve_tail=2)["lineage"]
    assert record["reserved_labels_visible_to_freezer"] is True
    assert record["blinded_holdout"] is False
    assert record["reserved_tail_scored"] is False


def test_tampered_lineage_and_snapshot_fail_closed(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    store = FeatureStore(db)
    snapshot = _snapshot(store)
    labels = _labels(snapshot)
    _freeze(db, snapshot, labels)
    stored = db.get("model-feature-lineage", "ridge-frozen")
    forged = dict(stored["value"])
    forged["t11_accepted"] = True
    db.put("model-feature-lineage", "ridge-frozen", forged, expected_version=stored["version"])
    with pytest.raises(ValueError, match="lineage_missing|lineage_tampered|lineage_safety_flags_invalid"):
        verify_frozen_lineage(db, "ridge-frozen")

    db2 = Database(str(tmp_path / "fresh.db"))
    store2 = FeatureStore(db2)
    snapshot2 = _snapshot(store2)
    _freeze(db2, snapshot2, _labels(snapshot2))
    item = db2.get("feature-snapshots", "snap-lineage")
    body = dict(item["value"])
    body["dataset_sha256"] = "0" * 64
    body.pop("snapshot_sha256")
    body["snapshot_sha256"] = digest(body)
    db2.put("feature-snapshots", "snap-lineage", body, expected_version=item["version"])
    with pytest.raises(ValueError, match="feature_snapshot_digest_mismatch|snapshot_lineage_mismatch|invalid_feature_snapshot"):
        verify_frozen_lineage(db2, "ridge-frozen")


def test_existing_unrelated_model_id_is_not_adopted(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    snapshot = _snapshot(FeatureStore(db))
    rows = build_training_rows(snapshot, _labels(snapshot))["rows"]
    ModelService(db).train("ridge-frozen", rows, holdout=4, feature_names=["x"])
    with pytest.raises(ValueError, match="model_id_already_used"):
        _freeze(db, snapshot, _labels(snapshot))


def test_reproduction_rejects_changed_inputs(tmp_path):
    db = Database(str(tmp_path / "lineage.db"))
    snapshot = _snapshot(FeatureStore(db))
    labels = _labels(snapshot)
    _freeze(db, snapshot, labels)
    changed = [dict(label) for label in labels]
    changed[0]["target"] = 9.0
    result = reproduce_frozen_lineage(
        db,
        snapshot=snapshot,
        labels=changed,
        model_id="ridge-frozen",
        frozen_by="researcher",
        holdout=4,
    )
    assert result["reproduced"] is False
    assert result["reason"] == "inputs_do_not_match_frozen_lineage"
    assert result["t11_accepted"] is False
