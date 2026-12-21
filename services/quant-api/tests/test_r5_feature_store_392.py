"""#392 regression tests: forged-digest snapshots, skew, staleness.

A snapshot digest proves only internal consistency.  These tests forge
snapshots with every hash recomputed and require validation to still
reject point-in-time leakage, wrong provenance and flipped safety flags.
"""

import copy
import hashlib

import pytest

from osiris_api.control_plane.database import Database, digest
from osiris_api.control_plane.features import FeatureStore


@pytest.fixture
def store(tmp_path):
    store = FeatureStore(Database(str(tmp_path / "features.db")))
    store.put("price", "BTC", 10, 10, 100.0, hashlib.sha256(b"price-src").hexdigest())
    store.put("volume", "BTC", 10, 10, 2.0, hashlib.sha256(b"volume-src").hexdigest())
    return store


def snapshot(store):
    return store.create_snapshot(
        "dataset-392",
        "alice",
        {"feature_names": ["price", "volume"],
         "joins": [{"entity": "BTC", "as_of_ms": 20}]},
    )["snapshot"]


def forge(snap, mutate):
    """Mutate a snapshot and recompute every digest, as a forging writer would."""
    forged = copy.deepcopy(snap)
    mutate(forged)
    for row in forged["rows"]:
        row["feature_vector_sha256"] = digest(
            {"feature_names": row["feature_names"], "values": row["values"],
             "features": row["features"]})
    forged["dataset_sha256"] = digest(
        {"feature_names": forged["feature_names"], "rows": forged["rows"]})
    forged.pop("snapshot_sha256")
    forged["snapshot_sha256"] = digest(forged)
    return forged


def test_valid_snapshot_still_validates_and_is_paper_only(store):
    snap = snapshot(store)
    assert FeatureStore._validated_snapshot(snap) == snap
    assert snap["live_trading_authorized"] is False
    assert store.get_snapshot("dataset-392") == snap


@pytest.mark.parametrize("mutate", [
    # Future leakage: feature available after the as-of decision time.
    lambda t: (t["rows"][0]["features"]["price"].update(event_ms=9999, available_ms=9999,
                                                         value=999.0),
               t["rows"][0].update(values=[999.0, 2.0])),
    # Event after availability (impossible provenance).
    lambda t: t["rows"][0]["features"]["price"].update(event_ms=15, available_ms=10),
    # Wrong entity / feature name inside the row.
    lambda t: t["rows"][0]["features"]["price"].update(entity="ETH"),
    lambda t: t["rows"][0]["features"]["price"].update(feature="other"),
    # Provenance hash that is not a hash.
    lambda t: t["rows"][0]["features"]["price"].update(source_hash="not-a-hash"),
    # Bool masquerading as a numeric feature value.
    lambda t: (t["rows"][0]["features"]["price"].update(value=True),
               t["rows"][0].update(values=[True, 2.0])),
    # Flipped safety flags / invented policy.
    lambda t: t.update(live_execution=True),
    lambda t: t.update(live_trading_authorized=True),
    lambda t: t.update(independent_model_approval=True),
    lambda t: t.update(time_provenance_independently_verified=True),
    lambda t: t.update(policy="latest-available-wins"),
    # Smuggled extra keys at every level.
    lambda t: t.update(extra="x"),
    lambda t: t["rows"][0].update(extra="x"),
    lambda t: t["rows"][0]["features"]["price"].update(extra="x"),
    # Join order / definition no longer normalized.
    lambda t: t.update(joins=[{"entity": "BTC", "as_of_ms": 20},
                               {"entity": "BTC", "as_of_ms": 20}]),
])
def test_forged_snapshot_with_recomputed_digests_is_rejected(store, mutate):
    forged = forge(snapshot(store), mutate)
    with pytest.raises(ValueError):
        FeatureStore._validated_snapshot(forged)


def test_forged_snapshot_in_store_fails_closed_on_read(store):
    snap = snapshot(store)
    forged = forge(snap, lambda t: t["rows"][0]["features"]["price"].update(
        event_ms=9999, available_ms=9999, value=999.0) or t["rows"][0].update(
        values=[999.0, 2.0]))
    store.db.put("feature-snapshots", "dataset-392", forged, expected_version=1)
    with pytest.raises(ValueError):
        store.get_snapshot("dataset-392")


def test_training_serving_consistency_detects_late_backfill_skew(store):
    snapshot(store)
    before = store.verify_training_serving_consistency("dataset-392")
    assert before["consistent"] is True
    assert before["live_trading_authorized"] is False
    assert before["rows"][0]["differing_features"] == []

    # Backfill available at/before as_of changes what serving selects now.
    store.put("price", "BTC", 15, 20, 150.0, hashlib.sha256(b"backfill").hexdigest())
    after = store.verify_training_serving_consistency("dataset-392")
    assert after["consistent"] is False
    assert after["rows"][0]["differing_features"] == ["price"]
    assert (after["rows"][0]["snapshot_feature_vector_sha256"]
            != after["rows"][0]["serving_feature_vector_sha256"])
    # The frozen snapshot itself is unchanged (immutable dataset).
    assert store.get_snapshot("dataset-392")["rows"][0]["values"] == [100.0, 2.0]


def test_training_serving_consistency_unknown_snapshot_fails_closed(store):
    with pytest.raises(ValueError, match="feature_snapshot_not_found"):
        store.verify_training_serving_consistency("missing")


def test_staleness_guard_rejects_ancient_features(store):
    assert store.vector("BTC", ["price"], 20, max_staleness_ms=10)["values"] == [100.0]
    with pytest.raises(ValueError, match="stale_point_in_time_feature"):
        store.vector("BTC", ["price"], 10**9, max_staleness_ms=10)
    with pytest.raises(ValueError, match="stale_point_in_time_feature"):
        store.point_in_time("BTC", ["price"], 21, max_staleness_ms=10)
    for invalid in (-1, True, 1.5, "10"):
        with pytest.raises(ValueError, match="invalid_feature_query"):
            store.vector("BTC", ["price"], 20, max_staleness_ms=invalid)
    # Without the guard the historical behaviour is unchanged.
    assert store.vector("BTC", ["price"], 10**9)["values"] == [100.0]


def test_unrepresentable_feature_value_fails_closed(store):
    with pytest.raises(ValueError, match="invalid_feature"):
        store.put("price", "BTC", 11, 11, 10**400, "a" * 64)
