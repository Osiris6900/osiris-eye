"""Team NETWORK: #397 sync/dedupe/conflict, #398 identity/trust/quarantine,
#375 quorum/split-brain fencing, #378 HLC + drift estimation.

Deterministic, single-process, paper-only.  These tests are not
independent-host evidence; that acceptance stays external/pending.
"""
import itertools

import pytest

from osiris_api.research_lab.network_convergence import (
    HybridLogicalClock, NodeSync, PeerTrust, QuorumFence,
    estimate_clock_drift)

FP_A = "a" * 64
FP_B = "b" * 64


def ev(event_id, node, key, value, physical, counter=0):
    return {"event_id": event_id, "node_id": node, "key": key,
            "value": value, "physical_ms": physical, "counter": counter}


# --- #397 node sync -------------------------------------------------------

EVENTS = [
    ev("e1", "node-a", "price", 100, 1000),
    ev("e2", "node-b", "price", 101, 1000),       # same ms: node id breaks tie
    ev("e3", "node-a", "qty", 5, 1001),
    ev("e4", "node-b", "qty", 7, 999),            # older write loses
    ev("e5", "node-a", "note", "x", 1002),
]


def test_sync_converges_for_every_arrival_order():
    digests = set()
    for order in itertools.permutations(EVENTS):
        sync = NodeSync()
        result = sync.merge(list(order))
        digests.add(result["state_digest"])
        assert result["state"] == {"price": 101, "qty": 5, "note": "x"}
        assert result["live_trading_authorized"] is False
        assert result["independent_hosts_verified"] is False
    assert len(digests) == 1


def test_sync_incremental_batches_converge_with_single_batch():
    one = NodeSync().merge(EVENTS)
    sync = NodeSync()
    sync.merge(EVENTS[3:])
    two = sync.merge(EVENTS[:3])
    assert one["state_digest"] == two["state_digest"]
    assert one["log_digest"] == two["log_digest"]


def test_sync_dedupes_identical_redelivery_idempotently():
    sync = NodeSync()
    first = sync.merge(EVENTS)
    again = sync.merge(EVENTS)
    assert again["accepted"] == 0 and again["duplicates"] == len(EVENTS)
    assert again["state_digest"] == first["state_digest"]


def test_sync_type_sensitive_values_are_distinct_events():
    sync = NodeSync()
    result = sync.merge([ev("e1", "node-a", "k", 1, 1000),
                         ev("e2", "node-a", "k", True, 1001)])
    assert result["state"] == {"k": True}
    assert result["conflicted_keys"] == ["k"]


def test_sync_equivocation_excludes_both_copies_any_order():
    honest = ev("e9", "node-a", "k", "honest", 1000)
    forged = ev("e9", "node-a", "k", "forged", 1000)
    for order in ([honest, forged], [forged, honest]):
        sync = NodeSync()
        result = sync.merge(order)
        assert result["equivocations"] == 1
        assert result["state"] == {}  # neither copy wins
        assert result["quarantine_advisories"][0]["reason"] == "equivocation"
        assert result["quarantine_advisories"][0]["peer_id"] == "node-a"


def test_sync_tombstone_blocks_older_resurrection():
    sync = NodeSync()
    sync.merge([{"event_id": "d1", "node_id": "node-a", "key": "k",
                 "deleted": True, "physical_ms": 2000, "counter": 0}])
    result = sync.merge([ev("w1", "node-b", "k", "stale", 1000)])
    assert result["state"] == {}
    newer = sync.merge([ev("w2", "node-b", "k", "fresh", 3000)])
    assert newer["state"] == {"k": "fresh"}


def test_sync_rejects_bad_events_and_fails_closed_when_full():
    sync = NodeSync(capacity=1)
    with pytest.raises(ValueError):
        sync.merge([ev("e1", "node-a", "k", float("nan"), 1000)])
    with pytest.raises(ValueError):
        sync.merge([{"event_id": "e1", "node_id": "node-a", "key": "k",
                     "deleted": True, "value": 1, "physical_ms": 1,
                     "counter": 0}])
    sync.merge([ev("e1", "node-a", "k", 1, 1000)])
    with pytest.raises(ValueError):
        sync.merge([ev("e2", "node-a", "k", 2, 1001)])


# --- #378 clock sync / ordering ------------------------------------------

def test_hlc_monotonic_under_wall_regression():
    clock = HybridLogicalClock("node-a")
    stamps = [clock.tick(w) for w in (1000, 900, 800, 1000, 1001)]
    keys = [tuple(s["order_key"]) for s in stamps]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)


def test_hlc_observe_orders_after_remote_and_rejects_future_skew():
    clock = HybridLogicalClock("node-a", max_skew_ms=250)
    clock.tick(1000)
    merged = clock.observe({"node_id": "node-b", "physical_ms": 1100,
                            "counter": 3}, wall_ms=1000)
    assert merged["accepted"] is True
    assert (merged["physical_ms"], merged["counter"]) == (1100, 4)
    skewed = clock.observe({"node_id": "node-b", "physical_ms": 99999,
                            "counter": 0}, wall_ms=1000)
    assert skewed["accepted"] is False
    assert skewed["orders_fail_closed"] is True
    # Rejected stamp must not drag the local clock forward.
    assert clock.tick(1000)["physical_ms"] == 1100


def test_drift_estimation_recovers_offset_and_ppm():
    # Remote runs 100 ppm fast with +40 ms offset.
    samples = [(t, t + 40 + t * 100e-6) for t in range(0, 100_001, 10_000)]
    result = estimate_clock_drift(samples)
    assert result["status"] == "healthy"
    assert abs(result["drift_ppm"] - 100.0) < 1.0
    assert abs(result["offset_ms"] - 50.0) < 1.0
    assert result["live_trading_authorized"] is False


def test_drift_estimation_fails_closed():
    assert estimate_clock_drift([(0, 0), (1, 1)])["status"] == "degraded"
    assert estimate_clock_drift(
        [(0, 0), (10, 10), (5, 5)])["reason"] == "local_time_not_monotonic"
    poisoned = [(t, t) for t in range(0, 50_001, 10_000)] + [(60_000, 66_000)]
    assert estimate_clock_drift(poisoned)["reason"] == "sample_outlier"
    fast = [(t, t + t * 5000e-6) for t in range(0, 100_001, 10_000)]
    assert estimate_clock_drift(fast)["reason"] == "drift_exceeded"
    assert estimate_clock_drift(
        [(0, 0), (1, float("nan")), (2, 2)])["status"] == "degraded"


# --- #398 peer identity / trust / quarantine ------------------------------

def test_trust_reputation_never_admits():
    trust = PeerTrust()
    assert trust.bind_identity("peer-1", FP_A, 0)["admitted"] is False
    for i in range(20):
        trust.record_behaviour("peer-1", "valid_message", True, i)
    decision = trust.decision("peer-1", 100)
    assert decision["admitted"] is False
    assert decision["reason"] == "reputation_never_admits"
    assert decision["admission_requires_allowlist"] is True


def test_trust_identity_rebind_and_sybil_claim_quarantine():
    trust = PeerTrust()
    trust.bind_identity("peer-1", FP_A, 0)
    rebound = trust.bind_identity("peer-1", FP_B, 10)
    assert rebound["bound"] is False
    assert trust.decision("peer-1", 20)["reason"] == "quarantined"
    sybil = trust.bind_identity("peer-2", FP_A, 10)
    assert sybil["bound"] is False
    assert sybil["reason"] == "fingerprint_already_bound"


def test_trust_unverified_or_equivocation_quarantines_severely():
    trust = PeerTrust()
    trust.bind_identity("peer-1", FP_A, 0)
    out = trust.record_behaviour("peer-1", "valid_message", False, 10)
    assert out["kind"] == "invalid_signature" and out["quarantined"] is True
    # Severe quarantine does not auto-expire and needs operator release.
    assert trust.decision("peer-1", 10**9)["reason"] == "quarantined"
    assert trust.release("peer-1", 10**9, False)["released"] is False
    assert trust.release("peer-1", 10**9, True)["released"] is True
    assert trust.decision("peer-1", 10**9)["admitted"] is False


def test_trust_bounded_score_decay_and_cooldown_release():
    trust = PeerTrust(quarantine_threshold=50, cooldown_ms=1000,
                      half_life_ms=1000)
    trust.bind_identity("peer-1", FP_A, 0)
    for _ in range(6):  # 6 x malformed(10) crosses threshold
        out = trust.record_behaviour("peer-1", "malformed_message", True, 0)
    assert out["quarantined"] is True and out["score"] <= 1000.0
    assert trust.release("peer-1", 500, True)["reason"] == \
        "cooldown_not_expired"
    assert trust.release("peer-1", 1000, True)["released"] is True
    decayed = trust.decision("peer-1", 100_000)["score"]
    assert decayed < 1.0


# --- #375 HA / split-brain -------------------------------------------------

def test_quorum_minority_partition_cannot_claim_or_write():
    fence = QuorumFence(cluster_size=5)
    minority = fence.claim("node-a", 1, ["node-a", "node-b"], now_ms=0)
    assert minority["claimed"] is False and minority["reason"] == "no_quorum"
    assert fence.check_write("node-a", 1, 0)["allowed"] is False
    # Duplicate voters do not inflate the vote count.
    dup = fence.claim("node-a", 1, ["node-a", "node-a", "node-a"], now_ms=0)
    assert dup["claimed"] is False


def test_quorum_failover_fences_stale_leader_and_lease_expiry():
    fence = QuorumFence(cluster_size=3, lease_ms=1000)
    claim = fence.claim("node-a", 1, ["node-a", "node-b"], now_ms=0)
    assert claim["claimed"] is True and claim["fencing_token"] == 1
    assert fence.check_write("node-a", 1, 500)["allowed"] is True
    assert fence.check_write("node-a", 1, 1000)["reason"] == "lease_expired"
    takeover = fence.claim("node-b", 2, ["node-b", "node-c"], now_ms=1000)
    assert takeover["claimed"] is True
    stale = fence.check_write("node-a", 1, 1100)
    assert stale["allowed"] is False
    assert fence.claim("node-a", 1, ["node-a", "node-b"],
                       now_ms=1100)["reason"] == "stale_epoch"


def test_split_brain_same_epoch_fences_both_until_higher_epoch():
    fence = QuorumFence(cluster_size=3)
    fence.claim("node-a", 1, ["node-a", "node-b"], now_ms=0)
    clash = fence.claim("node-c", 1, ["node-c", "node-b"], now_ms=10)
    assert clash["reason"] == "split_brain_detected"
    assert fence.check_write("node-a", 1, 20)["reason"] == \
        "split_brain_fenced"
    assert fence.check_write("node-c", 1, 20)["allowed"] is False
    resolved = fence.claim("node-c", 2, ["node-c", "node-b"], now_ms=30)
    assert resolved["claimed"] is True
    assert fence.check_write("node-c", 2, 40)["allowed"] is True
    assert fence.check_write("node-a", 1, 40)["allowed"] is False
