"""Concurrent replays of an isolated research run are idempotent."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from osiris_api.control_plane.database import Database
from osiris_api.control_plane.shadow import ShadowService


@pytest.mark.parametrize("conflicting", [False, True])
def test_shadow_concurrent_runs_preserve_first_result(tmp_path, monkeypatch, conflicting):
    db = Database(str(tmp_path / "shadow.db"))
    service = ShadowService(db)
    barrier = Barrier(2)
    original_get = db.get

    def get_with_simultaneous_start(collection, key):
        result = original_get(collection, key)
        if result is None and (collection, key) == ("shadow-runs", "race"):
            barrier.wait(timeout=5)
        return result

    monkeypatch.setattr(db, "get", get_with_simultaneous_start)

    def run(price):
        try:
            return service.run("race", [
                {"event_ms": 1, "price": "100", "target": 1},
                {"event_ms": 2, "price": price, "target": 0},
            ])
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, ["100", "200" if conflicting else "100"]))

    saved = original_get("shadow-runs", "race")
    assert saved["version"] == 1
    assert saved["value"]["broker_orders"] == 0
    assert saved["value"]["live_execution"] is False
    if conflicting:
        assert results.count("shadow_run_id_conflict") == 1
        assert results.count(saved["value"]) == 1
    else:
        assert results == [saved["value"], saved["value"]]
