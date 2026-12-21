"""#397 regression tests: strict state diff, bounded/atomic replay guard,
order-independent signed replication convergence. Paper-only; single-host
deterministic evidence, not independent-host acceptance."""
import threading

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from osiris_api.control_plane.database import Database
from osiris_api.control_plane.replication import Replicator
from osiris_api.prod_services import reconcile_service
from osiris_api.research_lab import reconcile


def test_diff_is_type_strict_not_loose_equality():
    # 1 == True == 1.0 in Python; as JSON states they are distinct and must
    # not be reported converged.
    for a, b in [({"x": 1}, {"x": True}), ({"x": 1}, {"x": 1.0}),
                 ({"x": {"y": 1}}, {"x": {"y": True}}),
                 ({"x": [1, 2]}, {"x": [1, True]}),
                 ({"x": 0.0}, {"x": -0.0})]:
        out = reconcile.diff(a, b)
        assert out["converged"] is False and out["conflict"] == ["x"]
    assert reconcile.diff({"x": [1, {"y": "z"}]},
                          {"x": [1, {"y": "z"}]})["converged"] is True


def test_diff_rejects_non_json_states_fail_closed():
    for bad in [{1: "x"}, {"x": float("nan")}, {"x": float("inf")},
                {"x": (1, 2)}, {"x": b"bytes"}, {"x": {1: 2}}]:
        with pytest.raises(ValueError):
            reconcile.diff(bad, {})
        with pytest.raises(ValueError):
            reconcile_service.reconcile(bad, {}, "op")
    deep = cur = {}
    for _ in range(40):
        cur["n"] = {}
        cur = cur["n"]
    with pytest.raises(ValueError, match="structure"):
        reconcile.diff(deep, {})


def test_audit_hash_binds_operator_and_never_coerces_keys():
    h_op = reconcile_service.reconcile({"a": 1}, {"a": 1}, "op-1")["audit"]["hash"]
    h_other = reconcile_service.reconcile({"a": 1}, {"a": 1}, "op-2")["audit"]["hash"]
    assert h_op != h_other
    with pytest.raises(ValueError):
        reconcile_service.reconcile({1: "x"}, {1: "x"}, "op")
    for bad_op in [" op", "op ", "x" * 129, "op\n1"]:
        with pytest.raises(ValueError):
            reconcile_service.reconcile({"a": 1}, {"a": 1}, bad_op)


def test_replay_guard_bounded_atomic_and_fail_closed():
    guard = reconcile.ReplayGuard(capacity=2)
    assert guard.admit("m1") and guard.admit("m2")
    assert guard.admit("m1") is False  # duplicate still rejected when full
    with pytest.raises(ValueError, match="replay_guard_full"):
        guard.admit("m3")  # never evict-and-readmit
    for bad in ["", " m", "m ", "x" * 129, None]:
        with pytest.raises(ValueError):
            reconcile.ReplayGuard().admit(bad)
    with pytest.raises(ValueError):
        reconcile.ReplayGuard(capacity=0)
    with pytest.raises(ValueError):
        reconcile.ReplayGuard(capacity=True)

    raced = reconcile.ReplayGuard()
    results = []
    threads = [threading.Thread(target=lambda: results.append(raced.admit("same")))
               for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1 and results.count(False) == 15


def _replica(tmp_path, name, trusted):
    return Replicator(Database(str(tmp_path / name)), trusted)


def test_replication_converges_regardless_of_batch_order(tmp_path):
    keys = {name: Ed25519PrivateKey.generate() for name in ("a", "b")}
    trusted = {name: key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        for name, key in keys.items()}
    events = [Replicator.sign("a", 1, "a1", {"cash": "10"}, keys["a"]),
              Replicator.sign("a", 2, "a2", {"cash": "11"}, keys["a"]),
              Replicator.sign("a", 3, "a3", {"cash": "12"}, keys["a"]),
              Replicator.sign("b", 1, "b1", {"cash": "20"}, keys["b"]),
              Replicator.sign("b", 2, "b2", {"cash": "21"}, keys["b"])]
    left = _replica(tmp_path, "left.db", trusted)
    right = _replica(tmp_path, "right.db", trusted)
    left.apply(events)
    # Same signed set, reversed/shuffled batches: previously raised
    # replication_gap even though every predecessor was in the batch.
    assert right.apply(list(reversed(events)))["inserted"] == 5
    assert left.converged_state() == right.converged_state()
    state = right.converged_state()
    assert state["origins"]["a"]["head_seq"] == 3
    assert state["origins"]["b"]["event_count"] == 2
    assert state["account_consensus_verified"] is False
    assert state["live_trading_authorized"] is False
    # Idempotent replay of the whole set, any order: all duplicates.
    replay = right.apply([events[3], events[0], events[4], events[1], events[2]])
    assert replay == {"inserted": 0, "duplicates": 5,
                      "account_consensus_verified": False}


def test_replication_true_gap_and_conflict_still_fail_closed(tmp_path):
    key = Ed25519PrivateKey.generate()
    trusted = {"a": key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)}
    replica = _replica(tmp_path, "r.db", trusted)
    e1 = Replicator.sign("a", 1, "e1", {"cash": "10"}, key)
    e3 = Replicator.sign("a", 3, "e3", {"cash": "12"}, key)
    with pytest.raises(ValueError, match="gap"):
        replica.apply([e3, e1])  # seq 2 genuinely missing: whole batch rolls back
    assert replica.export("a") == []
    replica.apply([e1])
    conflict = Replicator.sign("a", 1, "e1", {"cash": "999"}, key)
    e2 = Replicator.sign("a", 2, "e2", {"cash": "11"}, key)
    with pytest.raises(ValueError, match="conflict"):
        replica.apply([e2, conflict])
    assert [row["id"] for row in replica.export("a")] == ["e1"]
