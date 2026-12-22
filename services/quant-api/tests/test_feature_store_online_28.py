"""System 28: online feature store, event-time joins, PIT safety."""
import pytest

from osiris_api.feature_store_online import OnlineFeatureStore, evaluate_feature_store


def _store(tmp_path=None):
    store = OnlineFeatureStore(str(tmp_path / "features.sqlite3") if tmp_path else None)
    store.register_feature("momentum", max_staleness_ms=1000, source="research")
    return store


def test_pit_read_excludes_late_arriving_backfill():
    store = _store()
    store.put("AAA", "momentum", 1.0, event_time_ms=100, ingestion_time_ms=100)
    # Backfill true at t=150 but only learned at t=5000: must not leak
    # into a point-in-time read as of t=200.
    store.put("AAA", "momentum", 9.0, event_time_ms=150, ingestion_time_ms=5000)
    pit = store.get_point_in_time("AAA", ["momentum"], as_of_ms=200)
    assert pit["values"]["momentum"]["value"] == 1.0
    assert pit["point_in_time_safe"] is True
    later = store.online_latest("AAA", ["momentum"], now_ms=6000)
    assert later["values"]["momentum"]["value"] == 9.0
    assert later["values"]["momentum"]["stale"] is True  # age 5850 > ttl 1000


def test_event_time_join_and_durability(tmp_path):
    store = _store(tmp_path)
    store.put("AAA", "momentum", 1.0, event_time_ms=100, ingestion_time_ms=100)
    store.put("AAA", "momentum", 2.0, event_time_ms=300, ingestion_time_ms=300)
    joined = store.event_time_join(
        [{"entity": "AAA", "event_time_ms": 200, "label": 0.01},
         {"entity": "AAA", "event_time_ms": 400, "label": -0.02}], ["momentum"])
    assert [r["values"]["momentum"]["value"] for r in joined["rows"]] == [1.0, 2.0]
    reopened = OnlineFeatureStore(str(tmp_path / "features.sqlite3"))
    reopened.register_feature("momentum", max_staleness_ms=1000, source="research")
    assert reopened.online_latest("AAA", ["momentum"], now_ms=400)[
        "values"]["momentum"]["value"] == 2.0


def test_feature_store_fails_closed():
    store = _store()
    with pytest.raises(ValueError):  # unregistered feature
        store.put("AAA", "unknown", 1.0, event_time_ms=1, ingestion_time_ms=1)
    with pytest.raises(ValueError):  # bool value
        store.put("AAA", "momentum", True, event_time_ms=1, ingestion_time_ms=1)
    with pytest.raises(ValueError):  # ingestion before event
        store.put("AAA", "momentum", 1.0, event_time_ms=10, ingestion_time_ms=5)
    with pytest.raises(ValueError):  # missing with fail_on_missing
        store.get_point_in_time("ZZZ", ["momentum"], as_of_ms=10,
                                fail_on_missing=True)
    out = evaluate_feature_store({
        "definitions": [{"feature": "f"}], "rows": [
            {"entity": "AAA", "feature": "f", "value": 3.0,
             "event_time_ms": 1, "ingestion_time_ms": 1}],
        "entity": "AAA", "features": ["f"], "as_of_ms": 2})
    assert out["values"]["f"]["value"] == 3.0
