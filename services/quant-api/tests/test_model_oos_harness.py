"""Process-level leakage-adjusted walk-forward on a frozen snapshot.

These tests use a deterministic fixture. They are not a blinded holdout,
a calibrated execution-cost study, or T12 acceptance.
"""

import pytest

from osiris_api.control_plane.database import Database
from osiris_api.control_plane.features import FeatureStore
from osiris_api.model_feature_lineage import freeze_model_feature_lineage
from osiris_api.model_oos_harness import run_leakage_adjusted_walk_forward


def _source(index: int) -> str:
    return f"{index:064x}"


def _prepare(tmp_path, *, points: int = 17, gap: int = 50, reserve_tail: int = 0, withhold: bool = False):
    db = Database(str(tmp_path / "oos.db"))
    store = FeatureStore(db)
    joins = []
    for index in range(points):
        as_of = 1_000 + index * 100
        store.put("x", "BTC", as_of, as_of, float(index), _source(index))
        joins.append({"entity": "BTC", "as_of_ms": as_of})
    snapshot = store.create_snapshot(
        "snap-oos", "alice", {"feature_names": ["x"], "joins": joins}
    )["snapshot"]
    labels = []
    for offset, row in enumerate(snapshot["rows"]):
        if withhold and offset >= points - reserve_tail:
            labels.append({"withheld": True})
        else:
            labels.append({
                "target": 0.01 + 0.001 * row["values"][0],
                "label_available_ms": row["as_of_ms"] + gap,
            })
    freeze_model_feature_lineage(
        db,
        snapshot=snapshot,
        labels=labels,
        model_id="ridge-oos",
        frozen_by="researcher",
        holdout=4,
        reserve_tail=reserve_tail,
    )
    return db, snapshot, labels


def _run(db, snapshot, labels, **overrides):
    params = {
        "model_id": "ridge-oos",
        "snapshot": snapshot,
        "labels": labels,
        "reserve_tail": 0,
        "train_min": 8,
        "test_size": 4,
        "cost_bps": (0, 10, 25),
        "holdout": 4,
        "frozen_by": "researcher",
    }
    params.update(overrides)
    return run_leakage_adjusted_walk_forward(db, **params)


def test_walk_forward_is_deterministic_and_charges_turnover(tmp_path):
    db, snapshot, labels = _prepare(tmp_path)
    first = _run(db, snapshot, labels)
    second = _run(db, snapshot, labels)
    assert first == second
    assert first["report_sha256"]
    assert first["evidence_class"] == "process_level_walk_forward"
    assert first["blinded_holdout"] is False
    assert first["t12_accepted"] is False
    assert first["independent_leakage_review"] is False
    assert first["live_trading_authorized"] is False
    assert first["in_sample_metrics"] == "not_reported"
    assert first["calibrated_execution_costs"] is False
    assert first["market_impact_modeled"] is False
    assert first["borrow_modeled"] is False
    assert first["frozen_holdout_is_not_this_report"] is True
    assert first["fold_count"] == 2
    assert all(fold["purged_rows"] == 0 for fold in first["folds"])
    assert all(decision["position"] == 1 for fold in first["folds"] for decision in fold["decisions"])
    # Enter from flat and liquidate at the fold boundary: two units per fold.
    assert first["aggregate"]["0"]["unit_turnover"] == 4
    assert first["aggregate"]["10"]["unit_turnover"] == 4
    assert first["aggregate"]["25"]["fixed_cost_sum"] > first["aggregate"]["10"]["fixed_cost_sum"] > 0
    assert first["aggregate"]["0"]["net_return"] > first["aggregate"]["25"]["net_return"]


def test_overlapping_label_is_purged_before_the_refit(tmp_path):
    _db, snapshot, labels = _prepare(tmp_path, points=18, gap=50)
    # First fold starts at index 9. Make that boundary training label available
    # exactly when the test window starts, and keep one extra candidate row.
    boundary = snapshot["rows"][8]
    test_start = snapshot["rows"][9]["as_of_ms"]
    labels[8]["label_available_ms"] = test_start
    # The frozen lineage itself uses a single holdout at the end, so this
    # boundary label is still available before that holdout. Refreeze is not
    # required if we poison only the walk-forward view... the lineage hash
    # would no longer match. Refreeze under a new database instead.
    fresh = Database(str(tmp_path / "purged.db"))
    store = FeatureStore(fresh)
    joins = [{"entity": "BTC", "as_of_ms": row["as_of_ms"]} for row in snapshot["rows"]]
    for row in snapshot["rows"]:
        store.put("x", "BTC", row["as_of_ms"], row["as_of_ms"], row["values"][0], f"{row['as_of_ms']:064x}")
    rebound = store.create_snapshot("snap-oos", "alice", {"feature_names": ["x"], "joins": joins})["snapshot"]
    freeze_model_feature_lineage(
        fresh, snapshot=rebound, labels=labels, model_id="ridge-oos",
        frozen_by="researcher", holdout=4,
    )
    report = _run(fresh, rebound, labels)
    first = report["folds"][0]
    assert first["purged_rows"] == 1
    assert first["purged_event_ms"] == [boundary["as_of_ms"]]
    assert all(decision["event_ms"] != boundary["as_of_ms"] for decision in first["decisions"])
    assert first["train_rows"] >= 8
    assert report["t12_accepted"] is False


def test_purge_failure_does_not_emit_a_partial_report(tmp_path):
    _db, snapshot, labels = _prepare(tmp_path, points=17, gap=50)
    # Two boundary labels are available at the first test start. The extra
    # candidate row can absorb one purge, not two, so the fold fails closed.
    cutoff = snapshot["rows"][9]["as_of_ms"]
    labels[7]["label_available_ms"] = cutoff
    labels[8]["label_available_ms"] = cutoff
    fresh = Database(str(tmp_path / "tight.db"))
    store = FeatureStore(fresh)
    for row in snapshot["rows"]:
        store.put("x", "BTC", row["as_of_ms"], row["as_of_ms"], row["values"][0], f"{row['as_of_ms']:064x}")
    joins = [{"entity": "BTC", "as_of_ms": row["as_of_ms"]} for row in snapshot["rows"]]
    rebound = store.create_snapshot("snap-oos", "alice", {"feature_names": ["x"], "joins": joins})["snapshot"]
    freeze_model_feature_lineage(
        fresh, snapshot=rebound, labels=labels, model_id="ridge-oos",
        frozen_by="researcher", holdout=4,
    )
    with pytest.raises(ValueError, match="insufficient_purged_training"):
        _run(fresh, rebound, labels)


def test_reserved_tail_is_unscored_and_not_blinded(tmp_path):
    db, snapshot, labels = _prepare(tmp_path, points=19, reserve_tail=2, withhold=True)
    report = _run(db, snapshot, labels, reserve_tail=2)
    scored = [decision["event_ms"] for fold in report["folds"] for decision in fold["decisions"]]
    reserved = {row["as_of_ms"] for row in snapshot["rows"][-2:]}
    assert reserved.isdisjoint(scored)
    assert report["reserved_tail_scored"] is False
    assert report["reserved_labels_visible_to_freezer"] is False
    assert report["blinded_holdout"] is False
    assert report["t12_accepted"] is False


def test_changed_labels_do_not_reuse_the_frozen_lineage(tmp_path):
    db, snapshot, labels = _prepare(tmp_path)
    changed = [dict(label) for label in labels]
    changed[0]["target"] = 0.2
    with pytest.raises(ValueError, match="oos_inputs_do_not_match_lineage"):
        _run(db, snapshot, changed)
