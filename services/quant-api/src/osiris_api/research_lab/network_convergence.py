"""Team NETWORK convergence layer: #397 #398 #375 #378 (paper-only).

What already existed on main, and what this module adds on top of it:

* #397 ``reconcile.py`` compared two states (strict JSON diff) and guarded
  replay by message id, but nothing *merged* node event streams.  Here
  :class:`NodeSync` merges events deterministically: the same event set in
  any arrival order converges to the same state and digest, duplicates are
  deduplicated by content digest, an id reused with different content is
  equivocation (both copies excluded, order-independently, with a
  quarantine advisory), and tombstones stop older writes resurrecting a
  deleted key.
* #398 ``scripts/p2p_peer_quarantine.py`` scores and quarantines peers, but
  trust was not bound to a peer identity.  :class:`PeerTrust` binds a peer
  id to one identity fingerprint; rebinding or one fingerprint claiming
  several peer ids (Sybil shape) quarantines instead of admitting, only
  signature-verified behaviour moves the bounded score, and reputation
  never admits a peer (admission stays an explicit allowlist decision).
* #375 writer fencing stopped a second incarnation on one token, but there
  was no quorum rule.  :class:`QuorumFence` requires a strict majority of
  distinct voters and a strictly newer epoch to claim leadership, fences
  stale-epoch writes, and fails closed (both sides fenced) if two leaders
  ever appear in one epoch -- a minority partition can never write.
* #378 ``clock.py`` judged a single offset and per-stream sequencing, but
  did not estimate drift or order cross-node events under wall-clock
  regression.  :class:`HybridLogicalClock` stays monotonic when the wall
  clock steps backwards and rejects implausibly future remote stamps;
  :func:`estimate_clock_drift` fits offset + drift (ppm) from samples and
  fails closed on thin, non-monotonic or outlier-poisoned input.

Everything here is a deterministic in-process primitive.  It is *not*
independent-host evidence: ``independent_hosts_verified`` is always False
and multi-host chaos / cross-node acceptance stays pending external
evidence.  ``live_trading_authorized`` is always False.
"""
from __future__ import annotations

import hashlib
import json
import math

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


import re
import threading
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

LIVE_TRADING_AUTHORIZED = False
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
_MAX_DEPTH = 32
_MAX_NODES = 100_000
_MAX_COUNTER = 1_000_000


def _base(**extra) -> Dict:
    return {**extra, "live_trading_authorized": False,
            "independent_hosts_verified": False}


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _bounded_int(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _validate_json(value: object) -> None:
    pending, visited = [(value, 0)], 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if depth > _MAX_DEPTH or visited > _MAX_NODES:
            raise ValueError("value_structure_limit")
        if isinstance(node, dict):
            if any(not isinstance(key, str) for key in node):
                raise ValueError("value_string_keys_required")
            pending.extend((item, depth + 1) for item in node.values())
        elif isinstance(node, list):
            pending.extend((item, depth + 1) for item in node)
        elif isinstance(node, float):
            if not _finite(node):
                raise ValueError("value_non_finite_number")
        elif type(node) not in (str, int, bool, type(None)):
            raise ValueError("value_json_values_required")


def _canonical(value: object) -> str:
    # Type-sensitive: 1, 1.0 and True encode differently (as in reconcile.py).
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


# --------------------------------------------------------------------------
# #378 clock sync + event ordering
# --------------------------------------------------------------------------

class HybridLogicalClock:
    """Monotonic hybrid logical clock for one node.

    ``tick`` never goes backwards even if the wall clock does; ``observe``
    merges a remote stamp so causally-later local events sort after it,
    while a remote stamp implausibly far in the future (beyond the skew
    bound) is rejected instead of dragging this node's clock with it.
    """

    def __init__(self, node_id: str, max_skew_ms: int = 1000) -> None:
        if not _valid_id(node_id):
            raise ValueError("invalid_node_id")
        if not _bounded_int(max_skew_ms, 0, 300_000):
            raise ValueError("invalid_max_skew_ms")
        self.node_id = node_id
        self.max_skew_ms = max_skew_ms
        self._physical = 0
        self._counter = 0
        self._lock = threading.Lock()

    def _advance_locked(self, physical: int, counter: int) -> Tuple[int, int]:
        if counter > _MAX_COUNTER:  # spill into physical time, stay monotonic
            physical, counter = physical + 1, 0
        self._physical, self._counter = physical, counter
        return physical, counter

    def tick(self, wall_ms: int) -> Dict:
        if not _bounded_int(wall_ms, 0, 2**53 - 1):
            raise ValueError("invalid_wall_ms")
        with self._lock:
            if wall_ms > self._physical:
                physical, counter = self._advance_locked(wall_ms, 0)
            else:  # wall regression / same ms: counter keeps order
                physical, counter = self._advance_locked(
                    self._physical, self._counter + 1)
        return _base(node_id=self.node_id, physical_ms=physical,
                     counter=counter, order_key=[physical, counter,
                                                  self.node_id])

    def observe(self, remote: Dict, wall_ms: int) -> Dict:
        if not _bounded_int(wall_ms, 0, 2**53 - 1):
            raise ValueError("invalid_wall_ms")
        if not isinstance(remote, dict) or not _valid_id(remote.get("node_id")):
            return _base(accepted=False, reason="invalid_remote_stamp",
                         orders_fail_closed=True)
        r_phys, r_counter = remote.get("physical_ms"), remote.get("counter")
        if (not _bounded_int(r_phys, 0, 2**53 - 1)
                or not _bounded_int(r_counter, 0, _MAX_COUNTER)):
            return _base(accepted=False, reason="invalid_remote_stamp",
                         orders_fail_closed=True)
        if r_phys > wall_ms + self.max_skew_ms:
            return _base(accepted=False, reason="remote_clock_skew_exceeded",
                         skew_ms=r_phys - wall_ms, orders_fail_closed=True)
        with self._lock:
            physical = max(wall_ms, self._physical, r_phys)
            if physical == self._physical == r_phys:
                counter = max(self._counter, r_counter) + 1
            elif physical == self._physical:
                counter = self._counter + 1
            elif physical == r_phys:
                counter = r_counter + 1
            else:
                counter = 0
            physical, counter = self._advance_locked(physical, counter)
        return _base(accepted=True, reason="ok", node_id=self.node_id,
                     physical_ms=physical, counter=counter,
                     order_key=[physical, counter, self.node_id],
                     orders_fail_closed=False)


def estimate_clock_drift(samples: Sequence[Tuple[float, float]],
                         max_abs_drift_ppm: float = 500.0,
                         max_residual_ms: float = 50.0) -> Dict:
    """Fit remote offset + drift from ``(local_ms, remote_ms)`` samples.

    Least squares over offset-vs-local-time.  Fails closed on fewer than
    three samples, non-monotonic local time, non-finite values, a fitted
    drift beyond the bound, or any sample whose residual exceeds the
    bound (one poisoned sample must not certify a drifting clock).
    """
    def fail(reason: str) -> Dict:
        return _base(status="degraded", reason=reason,
                     orders_fail_closed=True)

    if (isinstance(samples, (str, bytes))
            or not isinstance(samples, (list, tuple)) or len(samples) < 3):
        return fail("insufficient_samples")
    if not (isinstance(max_abs_drift_ppm, (int, float))
            and not isinstance(max_abs_drift_ppm, bool)
            and _finite(max_abs_drift_ppm)
            and 0 < max_abs_drift_ppm <= 100_000):
        return fail("invalid_input")
    if not (isinstance(max_residual_ms, (int, float))
            and not isinstance(max_residual_ms, bool)
            and _finite(max_residual_ms)
            and 0 < max_residual_ms <= 60_000):
        return fail("invalid_input")
    points: List[Tuple[float, float]] = []
    for sample in samples:
        if not isinstance(sample, (list, tuple)) or len(sample) != 2:
            return fail("invalid_sample")
        local, remote = sample
        for value in (local, remote):
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not _finite(value)):
                return fail("invalid_sample")
        points.append((float(local), float(remote) - float(local)))
    if any(b[0] <= a[0] for a, b in zip(points, points[1:])):
        return fail("local_time_not_monotonic")
    n = len(points)
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    sxx = sum((p[0] - mean_x) ** 2 for p in points)
    if sxx <= 0:
        return fail("insufficient_samples")
    slope = sum((p[0] - mean_x) * (p[1] - mean_y) for p in points) / sxx
    intercept = mean_y - slope * mean_x
    drift_ppm = slope * 1_000_000.0
    residuals = [abs(y - (intercept + slope * x)) for x, y in points]
    if max(residuals) > max_residual_ms:
        return fail("sample_outlier")
    if abs(drift_ppm) > max_abs_drift_ppm:
        return _base(status="degraded", reason="drift_exceeded",
                     drift_ppm=drift_ppm, orders_fail_closed=True)
    return _base(status="healthy", reason="ok", samples=n,
                 offset_ms=intercept + slope * points[-1][0],
                 drift_ppm=drift_ppm, max_residual_ms=max(residuals),
                 orders_fail_closed=False)


# --------------------------------------------------------------------------
# #397 node sync: dedupe, conflict resolution, convergence
# --------------------------------------------------------------------------

class NodeSync:
    """Deterministic merge of cross-node key/value events.

    Events carry ``event_id``, ``node_id``, ``key``, ``value`` (or
    ``deleted: true``) and an HLC stamp ``physical_ms``/``counter``.
    Application order never matters: state is recomputed from the retained
    log in ``(physical_ms, counter, node_id, event_id)`` order, last writer
    wins per key, tombstones included.  Re-delivery of identical content
    is a duplicate; the same ``event_id`` with different content is
    equivocation -- every copy is excluded (so arrival order cannot decide
    which copy wins) and a quarantine advisory is emitted for the node.
    Capacity is bounded and fails closed rather than evicting history.
    """

    def __init__(self, capacity: int = 100_000) -> None:
        if not _bounded_int(capacity, 1, 1_000_000):
            raise ValueError("invalid_capacity")
        self.capacity = capacity
        self._by_id: Dict[str, Dict[str, Dict]] = {}  # id -> digest -> event
        self._lock = threading.Lock()

    @staticmethod
    def _validate_event(event: object) -> Dict:
        if not isinstance(event, dict):
            raise ValueError("invalid_event")
        if not _valid_id(event.get("event_id")):
            raise ValueError("invalid_event_id")
        if not _valid_id(event.get("node_id")):
            raise ValueError("invalid_node_id")
        key = event.get("key")
        if not isinstance(key, str) or not key or len(key) > 256:
            raise ValueError("invalid_key")
        if not _bounded_int(event.get("physical_ms"), 0, 2**53 - 1):
            raise ValueError("invalid_physical_ms")
        if not _bounded_int(event.get("counter"), 0, _MAX_COUNTER):
            raise ValueError("invalid_counter")
        deleted = event.get("deleted", False)
        if not isinstance(deleted, bool):
            raise ValueError("invalid_deleted")
        if deleted and "value" in event:
            raise ValueError("tombstone_must_not_carry_value")
        if not deleted:
            if "value" not in event:
                raise ValueError("value_required")
            _validate_json(event["value"])
        normalised = {
            "event_id": event["event_id"], "node_id": event["node_id"],
            "key": key, "physical_ms": event["physical_ms"],
            "counter": event["counter"], "deleted": deleted,
        }
        if not deleted:
            normalised["value"] = json.loads(_canonical(event["value"]))
        return normalised

    def merge(self, events: Iterable[Dict]) -> Dict:
        if isinstance(events, (str, bytes, dict)):
            raise ValueError("events_must_be_iterable_of_events")
        validated = [self._validate_event(event) for event in events]
        accepted = duplicates = equivocations = 0
        advisories = []
        with self._lock:
            new_ids = {e["event_id"] for e in validated} - set(self._by_id)
            if len(self._by_id) + len(new_ids) > self.capacity:
                raise ValueError("sync_log_full")
            for event in validated:
                digest = _digest(event)
                copies = self._by_id.setdefault(event["event_id"], {})
                if digest in copies:
                    duplicates += 1
                    continue
                copies[digest] = event
                if len(copies) > 1:
                    equivocations += 1
                    advisories.append({
                        "peer_id": event["node_id"],
                        "reason": "equivocation",
                        "event_id": event["event_id"],
                        "action": "quarantine_advisory",
                    })
                else:
                    accepted += 1
            state, applied, conflicts = self._converge_locked()
        return _base(
            accepted=accepted, duplicates=duplicates,
            equivocations=equivocations, quarantine_advisories=advisories,
            applied_events=applied, conflicted_keys=conflicts,
            state=state, state_digest=_digest(state),
            log_digest=_digest(sorted(
                digest for copies in self._by_id.values()
                for digest in copies)),
        )

    def peek(self, event: Dict) -> Dict:
        """Classify one event without recording it.

        Production wiring that must only record events after a durable
        commit (e.g. the verified-receipt consumer) peeks first: an
        event rejected downstream for an unrelated reason must not
        consume its id or poison a later corrected delivery, while an
        equivocating copy of an already-recorded event is still caught
        before any write.
        """
        validated = self._validate_event(event)
        digest = _digest(validated)
        with self._lock:
            copies = self._by_id.get(validated["event_id"], {})
            if len(copies) > 1 or (copies and digest not in copies):
                status = "equivocation"
            elif digest in copies:
                status = "duplicate"
            else:
                status = "new"
        return _base(status=status, event_id=validated["event_id"])

    def _converge_locked(self) -> Tuple[Dict, int, List[str]]:
        live = [next(iter(copies.values()))
                for copies in self._by_id.values() if len(copies) == 1]
        live.sort(key=lambda e: (e["physical_ms"], e["counter"],
                                 e["node_id"], e["event_id"]))
        state: Dict = {}
        writers: Dict[str, set] = {}
        for event in live:
            writers.setdefault(event["key"], set()).add(
                _digest({"deleted": event["deleted"],
                         "value": event.get("value")}))
            if event["deleted"]:
                state.pop(event["key"], None)
            else:
                state[event["key"]] = event["value"]
        conflicts = sorted(k for k, seen in writers.items() if len(seen) > 1)
        return state, len(live), conflicts

    def snapshot(self) -> Dict:
        with self._lock:
            state, applied, conflicts = self._converge_locked()
        return _base(state=state, state_digest=_digest(state),
                     applied_events=applied, conflicted_keys=conflicts)


# --------------------------------------------------------------------------
# #398 peer identity / trust / quarantine (identity-bound, deny-only)
# --------------------------------------------------------------------------

class PeerTrust:
    """Identity-bound, bounded peer trust.  Reputation never admits.

    A peer id binds to exactly one identity fingerprint (SHA-256 hex of
    the peer's public identity, verified by the Rust trust boundary --
    this layer records the binding, it does not verify signatures).
    Rebinding a peer id to a new fingerprint, or one fingerprint claiming
    a second peer id, quarantines rather than re-trusting.  Only behaviour
    events flagged ``signature_verified`` move the score; an unverified
    event quarantines for ``invalid_signature``.  Scores decay with time
    and are bounded; quarantine release needs both cooldown expiry and an
    explicit operator action.  ``decision`` can only deny or defer to the
    allowlist -- ``admitted`` is always False here.
    """

    WEIGHTS = {"invalid_signature": 100.0, "equivocation": 100.0,
               "malformed_message": 10.0, "duplicate_flood": 5.0,
               "stale_heartbeat": 5.0, "valid_message": -1.0}
    SEVERE = frozenset({"invalid_signature", "equivocation"})

    def __init__(self, quarantine_threshold: float = 50.0,
                 cooldown_ms: int = 900_000,
                 half_life_ms: int = 3_600_000,
                 max_peers: int = 4096) -> None:
        if (isinstance(quarantine_threshold, bool)
                or not isinstance(quarantine_threshold, (int, float))
                or not _finite(quarantine_threshold)
                or not 0 < quarantine_threshold <= 1000):
            raise ValueError("invalid_quarantine_threshold")
        if not _bounded_int(cooldown_ms, 1, 366 * 24 * 3600 * 1000):
            raise ValueError("invalid_cooldown_ms")
        if not _bounded_int(half_life_ms, 1, 366 * 24 * 3600 * 1000):
            raise ValueError("invalid_half_life_ms")
        if not _bounded_int(max_peers, 1, 65_536):
            raise ValueError("invalid_max_peers")
        self.threshold = float(quarantine_threshold)
        self.cooldown_ms = cooldown_ms
        self.half_life_ms = half_life_ms
        self.max_peers = max_peers
        self._peers: Dict[str, Dict] = {}
        self._by_fingerprint: Dict[str, str] = {}
        self._lock = threading.Lock()

    def _decayed(self, record: Dict, now_ms: int) -> float:
        elapsed = max(0, now_ms - record["updated_ms"])
        return record["score"] * (0.5 ** (elapsed / self.half_life_ms))

    def bind_identity(self, peer_id: str, fingerprint: str,
                      now_ms: int) -> Dict:
        if not _valid_id(peer_id):
            raise ValueError("invalid_peer_id")
        if not isinstance(fingerprint, str) \
                or _FINGERPRINT.fullmatch(fingerprint) is None:
            raise ValueError("invalid_fingerprint")
        if not _bounded_int(now_ms, 0, 2**53 - 1):
            raise ValueError("invalid_now_ms")
        with self._lock:
            record = self._peers.get(peer_id)
            owner = self._by_fingerprint.get(fingerprint)
            if record is not None and record["fingerprint"] != fingerprint:
                record["quarantined_until_ms"] = None  # severe: no auto-expiry
                record["quarantine_reason"] = "identity_rebind"
                return _base(peer_id=peer_id, bound=False,
                             reason="identity_rebind_quarantined",
                             admitted=False)
            if owner is not None and owner != peer_id:
                # One identity claiming many peer ids: Sybil shape.  Deny
                # the new claim; the original binding is untouched.
                return _base(peer_id=peer_id, bound=False,
                             reason="fingerprint_already_bound",
                             admitted=False)
            if record is None:
                if len(self._peers) >= self.max_peers:
                    raise ValueError("peer_table_full")
                self._peers[peer_id] = {
                    "fingerprint": fingerprint, "score": 0.0,
                    "updated_ms": now_ms, "quarantined_until_ms": 0,
                    "quarantine_reason": None}
                self._by_fingerprint[fingerprint] = peer_id
            return _base(peer_id=peer_id, bound=True, reason="ok",
                         admitted=False,
                         admission_requires_allowlist=True)

    def record_behaviour(self, peer_id: str, kind: str,
                         signature_verified: bool, now_ms: int) -> Dict:
        if kind not in self.WEIGHTS:
            raise ValueError("unknown_behaviour_kind")
        if not isinstance(signature_verified, bool):
            raise ValueError("invalid_signature_verified")
        if not _bounded_int(now_ms, 0, 2**53 - 1):
            raise ValueError("invalid_now_ms")
        with self._lock:
            record = self._peers.get(peer_id)
            if record is None:
                return _base(peer_id=peer_id, recorded=False,
                             reason="unknown_peer", admitted=False)
            if not signature_verified:
                kind = "invalid_signature"
            score = self._decayed(record, now_ms) + self.WEIGHTS[kind]
            record["score"] = min(1000.0, max(0.0, score))
            record["updated_ms"] = now_ms
            if kind in self.SEVERE or record["score"] >= self.threshold:
                record["quarantine_reason"] = kind
                record["quarantined_until_ms"] = (
                    None if kind in self.SEVERE
                    else now_ms + self.cooldown_ms)
            return _base(peer_id=peer_id, recorded=True, kind=kind,
                         score=record["score"],
                         quarantined=record["quarantine_reason"] is not None,
                         admitted=False)

    def release(self, peer_id: str, now_ms: int,
                operator_approved: bool) -> Dict:
        if not _bounded_int(now_ms, 0, 2**53 - 1):
            raise ValueError("invalid_now_ms")
        with self._lock:
            record = self._peers.get(peer_id)
            if record is None:
                return _base(peer_id=peer_id, released=False,
                             reason="unknown_peer", admitted=False)
            if record["quarantine_reason"] is None:
                return _base(peer_id=peer_id, released=False,
                             reason="not_quarantined", admitted=False)
            if operator_approved is not True:
                return _base(peer_id=peer_id, released=False,
                             reason="operator_approval_required",
                             admitted=False)
            until = record["quarantined_until_ms"]
            if until is not None and now_ms < until:
                return _base(peer_id=peer_id, released=False,
                             reason="cooldown_not_expired", admitted=False)
            record["quarantine_reason"] = None
            record["quarantined_until_ms"] = 0
            record["score"] = min(record["score"], self.threshold / 2)
            record["updated_ms"] = now_ms
            return _base(peer_id=peer_id, released=True, reason="ok",
                         admitted=False,
                         admission_requires_allowlist=True)

    def decision(self, peer_id: str, now_ms: int) -> Dict:
        """Deny-only decision: this layer can never admit a peer."""
        if not _bounded_int(now_ms, 0, 2**53 - 1):
            raise ValueError("invalid_now_ms")
        with self._lock:
            record = self._peers.get(peer_id)
            if record is None:
                return _base(peer_id=peer_id, admitted=False,
                             reason="unknown_peer",
                             admission_requires_allowlist=True)
            score = self._decayed(record, now_ms)
            until = record["quarantined_until_ms"]
            quarantined = record["quarantine_reason"] is not None and (
                until is None or now_ms < until)
            if quarantined:
                return _base(peer_id=peer_id, admitted=False,
                             reason="quarantined",
                             quarantine_reason=record["quarantine_reason"],
                             score=score,
                             admission_requires_allowlist=True)
            return _base(peer_id=peer_id, admitted=False,
                         reason="reputation_never_admits",
                         score=score, admission_requires_allowlist=True)


# --------------------------------------------------------------------------
# #375 HA / split-brain: quorum claim + epoch fencing
# --------------------------------------------------------------------------

class QuorumFence:
    """Leader claim by strict-majority quorum, writes fenced by epoch.

    A claim needs distinct voters forming a strict majority of the fixed
    cluster and an epoch strictly greater than any seen before; the epoch
    is the fencing token.  A partitioned minority cannot reach quorum, so
    it can never claim or write.  If two different leaders ever hold the
    same epoch (split brain), both are fenced until a higher-epoch quorum
    claim resolves it.  Lease expiry fences writes even for the leader.
    This is a deterministic model: real multi-host chaos evidence remains
    external and pending.
    """

    def __init__(self, cluster_size: int, lease_ms: int = 30_000) -> None:
        if not _bounded_int(cluster_size, 1, 1024):
            raise ValueError("invalid_cluster_size")
        if not _bounded_int(lease_ms, 1, 3_600_000):
            raise ValueError("invalid_lease_ms")
        self.cluster_size = cluster_size
        self.quorum = cluster_size // 2 + 1
        self.lease_ms = lease_ms
        self._epoch = 0
        self._leader: Optional[str] = None
        self._lease_until_ms = 0
        self._split_brain = False
        self._lock = threading.Lock()

    def claim(self, leader_id: str, epoch: int, voters: Sequence[str],
              now_ms: int) -> Dict:
        if not _valid_id(leader_id):
            raise ValueError("invalid_leader_id")
        if not _bounded_int(epoch, 1, 2**53 - 1):
            raise ValueError("invalid_epoch")
        if not _bounded_int(now_ms, 0, 2**53 - 1):
            raise ValueError("invalid_now_ms")
        if isinstance(voters, (str, bytes)) \
                or not isinstance(voters, (list, tuple)):
            raise ValueError("invalid_voters")
        distinct = set()
        for voter in voters:
            if not _valid_id(voter):
                raise ValueError("invalid_voter")
            distinct.add(voter)
        with self._lock:
            if len(distinct) < self.quorum:
                return _base(claimed=False, reason="no_quorum",
                             votes=len(distinct), quorum=self.quorum,
                             writes_fail_closed=True)
            if epoch < self._epoch:
                return _base(claimed=False, reason="stale_epoch",
                             epoch=self._epoch, writes_fail_closed=True)
            if epoch == self._epoch and self._leader is not None \
                    and leader_id != self._leader:
                # Two quorum-backed leaders in one epoch: fail closed.
                self._split_brain = True
                return _base(claimed=False, reason="split_brain_detected",
                             epoch=epoch, writes_fail_closed=True)
            if epoch == self._epoch and leader_id == self._leader \
                    and not self._split_brain:
                self._lease_until_ms = now_ms + self.lease_ms  # renewal
                return _base(claimed=True, reason="lease_renewed",
                             leader_id=leader_id, epoch=epoch,
                             fencing_token=epoch,
                             lease_until_ms=self._lease_until_ms,
                             writes_fail_closed=False)
            self._epoch = epoch
            self._leader = leader_id
            self._split_brain = False
            self._lease_until_ms = now_ms + self.lease_ms
            return _base(claimed=True, reason="ok", leader_id=leader_id,
                         epoch=epoch, fencing_token=epoch,
                         lease_until_ms=self._lease_until_ms,
                         writes_fail_closed=False)

    def check_write(self, leader_id: str, fencing_token: int,
                    now_ms: int) -> Dict:
        if not _bounded_int(now_ms, 0, 2**53 - 1):
            raise ValueError("invalid_now_ms")
        with self._lock:
            def deny(reason: str) -> Dict:
                return _base(allowed=False, reason=reason,
                             epoch=self._epoch, writes_fail_closed=True)
            if self._split_brain:
                return deny("split_brain_fenced")
            if self._leader is None:
                return deny("no_leader")
            if leader_id != self._leader:
                return deny("not_leader")
            if type(fencing_token) is not int \
                    or fencing_token != self._epoch:
                return deny("stale_fencing_token")
            if now_ms >= self._lease_until_ms:
                return deny("lease_expired")
            return _base(allowed=True, reason="ok", leader_id=leader_id,
                         epoch=self._epoch, writes_fail_closed=False)
