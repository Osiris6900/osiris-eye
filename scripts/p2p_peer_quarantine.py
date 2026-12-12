#!/usr/bin/env python3
"""Local-only peer quarantine. Reputation never admits a peer.

Advisory scores and rankings can be labeled, and explicit quarantine reasons
can deny a peer. Neither one allowlists a peer, overrides a block, or turns an
unverified peer into an admitted peer. Severe bans are not evicted to free a
slot. This process does not measure other hosts and does not authorize live
trading. ``LIVE_EXECUTION_ENABLED`` stays false.
"""
from __future__ import annotations

import argparse
import json
import math
import re

SCHEMA = "osiris.peer_quarantine.v1"
EVIDENCE_SCHEMA = "osiris.peer_quarantine.evidence.v1"
RELEASE_SCHEMA = "osiris.peer_quarantine.release.v1"
LIVE_EXECUTION_ENABLED = False
if LIVE_EXECUTION_ENABLED is not False:
    raise RuntimeError("live_execution_must_stay_disabled")

REASONS = (
    "invalid_signature",
    "eclipse_sybil_suspicion",
    "malformed_message_flood",
    "equivocation",
    "stale_heartbeat",
    "operator",
)
SEVERE_REASONS = frozenset({
    "invalid_signature",
    "eclipse_sybil_suspicion",
    "equivocation",
    "operator",
})
TTL_REASONS = frozenset({
    "malformed_message_flood",
    "stale_heartbeat",
})
DEFAULT_TTL_MS = {
    "malformed_message_flood": 900_000,
    "stale_heartbeat": 300_000,
}
DEFAULT_WEIGHTS = {
    "latency_ms": 1.0,
    "disconnects": 20.0,
    "duplicates": 2.0,
    "delivery_shortfall": 0.1,
}
POLICY_KEYS = frozenset({
    "max_entries", "max_denylist", "max_release_audit", "cooldown_ms",
    "ttl_ms", "enter_threshold", "exit_threshold", "weights",
})
WEIGHT_KEYS = frozenset(DEFAULT_WEIGHTS)
MAX_TIME_MS = 2**53 - 1
MAX_EVENTS = 128
_PEER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ABSENT = object()


class QuarantinePolicyError(ValueError):
    """A threshold or weight is missing, non-finite, or out of range."""


def _finite_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _bounded_int(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def valid_peer_id(value: object) -> bool:
    return isinstance(value, str) and _PEER_ID.fullmatch(value) is not None


def _valid_text(value: object, limit: int = 160) -> bool:
    return (
        isinstance(value, str)
        and value == value.strip()
        and 1 <= len(value) <= limit
        and all(32 <= ord(char) < 127 for char in value)
    )


def load_policy(mapping: object) -> "QuarantinePolicy":
    """Validate a policy mapping. Non-finite weights and thresholds are refused."""
    if not isinstance(mapping, dict) or set(mapping) != POLICY_KEYS:
        raise QuarantinePolicyError("policy_fields")
    ttl = mapping["ttl_ms"]
    weights = mapping["weights"]
    if not isinstance(ttl, dict) or set(ttl) != TTL_REASONS:
        raise QuarantinePolicyError("severe_ttl" if isinstance(ttl, dict) and (set(ttl) & SEVERE_REASONS) else "ttl_fields")
    if not isinstance(weights, dict) or set(weights) != WEIGHT_KEYS:
        raise QuarantinePolicyError("weight_fields")
    if not _bounded_int(mapping["max_entries"], 1, 4096):
        raise QuarantinePolicyError("max_entries")
    if not _bounded_int(mapping["max_denylist"], 1, 4096):
        raise QuarantinePolicyError("max_denylist")
    if not _bounded_int(mapping["max_release_audit"], 1, 4096):
        raise QuarantinePolicyError("max_release_audit")
    if not _bounded_int(mapping["cooldown_ms"], 1, 366 * 24 * 60 * 60 * 1000):
        raise QuarantinePolicyError("cooldown_ms")
    parsed_ttl = {}
    for reason, duration in ttl.items():
        if not _bounded_int(duration, 1, 366 * 24 * 60 * 60 * 1000):
            raise QuarantinePolicyError("ttl_ms")
        parsed_ttl[reason] = duration
    parsed_weights = {}
    for name, weight in weights.items():
        if not _finite_number(weight) or not 0 <= float(weight) <= 1_000_000:
            raise QuarantinePolicyError("non_finite_weight:" + name)
        parsed_weights[name] = float(weight)
    enter = mapping["enter_threshold"]
    exit_ = mapping["exit_threshold"]
    if not _finite_number(enter) or not _finite_number(exit_):
        raise QuarantinePolicyError("non_finite_threshold")
    if not 0 <= float(exit_) < float(enter) <= 1e12:
        raise QuarantinePolicyError("hysteresis_inverted")
    return QuarantinePolicy(
        max_entries=mapping["max_entries"],
        max_denylist=mapping["max_denylist"],
        max_release_audit=mapping["max_release_audit"],
        cooldown_ms=mapping["cooldown_ms"],
        ttl_ms=parsed_ttl,
        enter_threshold=float(enter),
        exit_threshold=float(exit_),
        weights=parsed_weights,
    )


class QuarantinePolicy:
    """Finite local limits. Construction goes through ``load_policy``."""

    def __init__(
        self, *, max_entries, max_denylist, max_release_audit, cooldown_ms,
        ttl_ms, enter_threshold, exit_threshold, weights,
    ):
        if not _bounded_int(max_entries, 1, 4096):
            raise QuarantinePolicyError("max_entries")
        if not _bounded_int(max_denylist, 1, 4096):
            raise QuarantinePolicyError("max_denylist")
        if not _bounded_int(max_release_audit, 1, 4096):
            raise QuarantinePolicyError("max_release_audit")
        if not _bounded_int(cooldown_ms, 1, 366 * 24 * 60 * 60 * 1000):
            raise QuarantinePolicyError("cooldown_ms")
        if not isinstance(ttl_ms, dict) or set(ttl_ms) != TTL_REASONS:
            raise QuarantinePolicyError("severe_ttl" if isinstance(ttl_ms, dict) and (set(ttl_ms) & SEVERE_REASONS) else "ttl_fields")
        if not isinstance(weights, dict) or set(weights) != WEIGHT_KEYS:
            raise QuarantinePolicyError("weight_fields")
        parsed_ttl = {}
        for reason, duration in ttl_ms.items():
            if not _bounded_int(duration, 1, 366 * 24 * 60 * 60 * 1000):
                raise QuarantinePolicyError("ttl_ms")
            parsed_ttl[reason] = duration
        parsed_weights = {}
        for name, weight in weights.items():
            if not _finite_number(weight) or not 0 <= float(weight) <= 1_000_000:
                raise QuarantinePolicyError("non_finite_weight:" + name)
            parsed_weights[name] = float(weight)
        if not _finite_number(enter_threshold) or not _finite_number(exit_threshold):
            raise QuarantinePolicyError("non_finite_threshold")
        if not 0 <= float(exit_threshold) < float(enter_threshold) <= 1e12:
            raise QuarantinePolicyError("hysteresis_inverted")
        self.max_entries = max_entries
        self.max_denylist = max_denylist
        self.max_release_audit = max_release_audit
        self.cooldown_ms = cooldown_ms
        self.ttl_ms = parsed_ttl
        self.enter_threshold = float(enter_threshold)
        self.exit_threshold = float(exit_threshold)
        self.weights = parsed_weights

    @staticmethod
    def default() -> "QuarantinePolicy":
        return load_policy({
            "max_entries": 32,
            "max_denylist": 32,
            "max_release_audit": 64,
            "cooldown_ms": 60_000,
            "ttl_ms": dict(DEFAULT_TTL_MS),
            "enter_threshold": 1000,
            "exit_threshold": 200,
            "weights": dict(DEFAULT_WEIGHTS),
        })


def _envelope(**fields) -> dict:
    body = {
        "schema": SCHEMA,
        "scope": "local-only",
        "multi_host_acceptance_evidence": False,
        "multi_host_measured": False,
        "live_trading_authorized": False,
        "live_execution_enabled": False,
        "automatic_routing_enabled": False,
        "reputation_can_admit": False,
        "admission_granted_by_reputation": False,
    }
    body.update(fields)
    if body.get("admit") is True:
        body["reputation_can_admit"] = False
        body["admission_granted_by_reputation"] = False
        body["live_trading_authorized"] = False
        body["live_execution_enabled"] = False
    return body


class PeerQuarantine:
    """Bounded quarantine. A score cannot grant admission."""

    def __init__(self, policy: QuarantinePolicy | None = None):
        self.policy = policy if policy is not None else QuarantinePolicy.default()
        if not isinstance(self.policy, QuarantinePolicy):
            raise QuarantinePolicyError("policy_type")
        self._bans: dict[str, dict] = {}
        self._cooldowns: dict[str, dict] = {}
        self._denylist: dict[str, dict] = {}
        self._release_audit: list[dict] = []
        self._events: list[dict] = []
        self._watermark_ms: int | None = None
        self._sequence = 0
        self._admission_closed = False

    def quarantine(self, peer_id: object, reason: object, now_ms: object, *, operator_id: object = None) -> dict:
        """Record a restriction. The result never admits the peer."""
        rejected = self._reject_inputs(peer_id, now_ms)
        if reason not in REASONS:
            return _envelope(admit=False, recorded=False, fail_closed=True, reason="unknown_reason",
                             peer_id=peer_id if valid_peer_id(peer_id) else None, state_unchanged=True)
        if reason == "operator":
            if not valid_peer_id(operator_id):
                return _envelope(admit=False, recorded=False, fail_closed=True, reason="malformed_operator_id",
                                 peer_id=peer_id if valid_peer_id(peer_id) else None, state_unchanged=True)
        elif operator_id is not None:
            return _envelope(admit=False, recorded=False, fail_closed=True, reason="unexpected_operator_id",
                             peer_id=peer_id if valid_peer_id(peer_id) else None, state_unchanged=True)
        if rejected is not None:
            return rejected
        assert valid_peer_id(peer_id) and type(now_ms) is int
        self._watermark_ms = now_ms
        if peer_id in self._denylist:
            return _envelope(admit=False, recorded=False, fail_closed=True, reason="capacity_rejected",
                             peer_id=peer_id, trigger_reason=self._denylist[peer_id]["reason"])
        if peer_id in self._bans:
            self._upgrade(self._bans[peer_id], reason, now_ms, operator_id if reason == "operator" else None)
            self._event("quarantine_refresh", peer_id=peer_id, reason=reason, now_ms=now_ms)
            return _envelope(admit=False, recorded=True, fail_closed=True, reason="quarantined",
                             peer_id=peer_id, trigger_reason=self._bans[peer_id]["reason"])
        if len(self._bans) >= self.policy.max_entries and not self._evict_one_expired(now_ms):
            if len(self._denylist) >= self.policy.max_denylist:
                # An identity we cannot store must not become admissible later.
                self._admission_closed = True
                return _envelope(admit=False, recorded=False, fail_closed=True, reason="capacity_fail_closed",
                                 peer_id=peer_id, bans_unchanged=True, denylist_unchanged=True,
                                 admission_closed=True)
            self._denylist[peer_id] = {
                "peer_id": peer_id,
                "reason": reason,
                "at_ms": now_ms,
                "operator_id": operator_id if reason == "operator" else None,
            }
            self._cooldowns.pop(peer_id, None)
            self._event("capacity_denylist", peer_id=peer_id, reason=reason, now_ms=now_ms)
            return _envelope(admit=False, recorded=True, fail_closed=True, reason="capacity_rejected",
                             peer_id=peer_id, trigger_reason=reason)
        expires = None if reason in SEVERE_REASONS else now_ms + self.policy.ttl_ms[reason]
        self._bans[peer_id] = {
            "peer_id": peer_id,
            "reason": reason,
            "severe": reason in SEVERE_REASONS,
            "quarantined_at_ms": now_ms,
            "expires_at_ms": expires,
            "operator_id": operator_id if reason == "operator" else None,
        }
        self._cooldowns.pop(peer_id, None)
        self._event("quarantine", peer_id=peer_id, reason=reason, now_ms=now_ms)
        return _envelope(admit=False, recorded=True, fail_closed=True, reason="quarantined",
                         peer_id=peer_id, trigger_reason=reason)

    def release(self, peer_id: object, now_ms: object, *, operator_id: object, release_reason: object) -> dict:
        """Operator release. Appends an audit record, then holds the cooldown. Does not admit."""
        if not valid_peer_id(operator_id):
            return _envelope(admit=False, released=False, fail_closed=True, reason="malformed_operator_id",
                             state_unchanged=True)
        if not _valid_text(release_reason):
            return _envelope(admit=False, released=False, fail_closed=True, reason="malformed_release_reason",
                             state_unchanged=True)
        rejected = self._reject_inputs(peer_id, now_ms)
        if rejected is not None:
            return rejected
        assert valid_peer_id(peer_id) and type(now_ms) is int
        ban = self._bans.get(peer_id)
        denied = self._denylist.get(peer_id)
        if ban is None and denied is None:
            self._watermark_ms = now_ms
            reason = "cooldown_held" if self._restriction(peer_id, now_ms) == "cooldown" else "not_quarantined"
            return _envelope(admit=False, released=False, fail_closed=True, reason=reason, peer_id=peer_id)
        if len(self._release_audit) >= self.policy.max_release_audit:
            return _envelope(admit=False, released=False, fail_closed=True, reason="release_audit_full",
                             peer_id=peer_id, bans_unchanged=True, state_unchanged=True)
        if not self._cooldown_slot_available(peer_id, now_ms):
            return _envelope(admit=False, released=False, fail_closed=True, reason="cooldown_capacity_fail_closed",
                             peer_id=peer_id, bans_unchanged=True)
        self._watermark_ms = now_ms
        until = now_ms + self.policy.cooldown_ms
        prior_reason = ban["reason"] if ban is not None else denied["reason"]
        prior_severe = True if ban is None else bool(ban["severe"])
        prior_record = "ban" if ban is not None else "denylist"
        if ban is not None:
            del self._bans[peer_id]
        else:
            del self._denylist[peer_id]
        self._cooldowns[peer_id] = {
            "peer_id": peer_id,
            "until_ms": until,
            "source": "manual_release",
            "prior_reason": prior_reason,
        }
        self._sequence += 1
        record = {
            "schema": RELEASE_SCHEMA,
            "sequence": self._sequence,
            "peer_id": peer_id,
            "operator_id": operator_id,
            "release_reason": release_reason,
            "prior_reason": prior_reason,
            "prior_severe": prior_severe,
            "prior_record": prior_record,
            "released_at_ms": now_ms,
            "cooldown_until_ms": until,
        }
        self._release_audit.append(record)
        self._event("manual_release", peer_id=peer_id, now_ms=now_ms, sequence=self._sequence)
        return _envelope(admit=False, released=True, fail_closed=True, reason="cooldown",
                         peer_id=peer_id, audit=dict(record))

    def expire_due(self, now_ms: object) -> dict:
        """Move elapsed TTL bans into cooldown. Severe bans stay."""
        rejected = self._reject_time(now_ms)
        if rejected is not None:
            return rejected
        assert type(now_ms) is int
        self._watermark_ms = now_ms
        self._sweep_elapsed_cooldowns(now_ms)
        moved = []
        retained = []
        for peer_id in sorted(self._bans):
            ban = self._bans[peer_id]
            if ban["severe"] or ban["expires_at_ms"] is None or ban["expires_at_ms"] > now_ms:
                continue
            if self._retire_expired_ban(peer_id, now_ms):
                moved.append(peer_id)
            else:
                retained.append(peer_id)
        return _envelope(admit=False, fail_closed=True, reason="expire_due", expired=moved,
                         retained_active=retained, live_execution_enabled=False)

    def admission(
        self, peer_id: object, now_ms: object, *, verified: object, blocked: object,
        advisory_cost: object = _ABSENT,
    ) -> dict:
        """Deny unless the peer is explicitly verified and not restricted.

        A finite advisory cost never flips this decision to admit. A non-finite
        cost fails closed.
        """
        if not valid_peer_id(peer_id):
            return _envelope(admit=False, fail_closed=True, reason="malformed_peer_id", peer_id=None,
                             state_unchanged=True)
        time_error = self._time_status(now_ms)
        if time_error is not None:
            return _envelope(admit=False, fail_closed=True, reason=time_error, peer_id=peer_id,
                             state_unchanged=True)
        if verified is not True and verified is not False:
            return _envelope(admit=False, fail_closed=True, reason="malformed_admission_input",
                             peer_id=peer_id, state_unchanged=True)
        if blocked is not True and blocked is not False:
            return _envelope(admit=False, fail_closed=True, reason="malformed_admission_input",
                             peer_id=peer_id, state_unchanged=True)
        if advisory_cost is not _ABSENT and not _finite_number(advisory_cost):
            return _envelope(admit=False, fail_closed=True, reason="non_finite_advisory",
                             peer_id=peer_id, state_unchanged=True)
        assert type(now_ms) is int
        self._watermark_ms = now_ms
        restriction = self._restriction(peer_id, now_ms)
        if restriction is not None:
            return _envelope(admit=False, fail_closed=True, reason=restriction, peer_id=peer_id,
                             trigger_reason=self._trigger(peer_id))
        if self._admission_closed:
            return _envelope(admit=False, fail_closed=True, reason="capacity_fail_closed", peer_id=peer_id,
                             admission_closed=True)
        if blocked is True:
            return _envelope(admit=False, fail_closed=True, reason="blocked", peer_id=peer_id)
        if verified is not True:
            return _envelope(admit=False, fail_closed=True, reason="unverified", peer_id=peer_id)
        return _envelope(admit=True, fail_closed=False, reason="verified_not_restricted", peer_id=peer_id,
                         admission_basis="verified_not_restricted")

    def gate_advisory(
        self, ranking: object, now_ms: object, *, verified_peer_ids: object, blocked_peer_ids: object,
    ) -> dict:
        """Apply admission to an advisory ranking without letting rank admit anyone."""
        if not isinstance(verified_peer_ids, (set, frozenset)) or not isinstance(blocked_peer_ids, (set, frozenset)):
            return _envelope(admit_any=False, fail_closed=True, reason="malformed_peer_set",
                             decisions=[], state_unchanged=True)
        if any(not valid_peer_id(item) for item in verified_peer_ids | blocked_peer_ids):
            return _envelope(admit_any=False, fail_closed=True, reason="malformed_peer_set",
                             decisions=[], state_unchanged=True)
        time_error = self._time_status(now_ms)
        if time_error is not None:
            return _envelope(admit_any=False, fail_closed=True, reason=time_error, decisions=[],
                             state_unchanged=True)
        if not isinstance(ranking, dict):
            return _envelope(admit_any=False, fail_closed=True, reason="invalid_ranking", decisions=[],
                             state_unchanged=True)
        claims = (
            ranking.get("status") == "advisory_only"
            and ranking.get("live_trading_authorized") is False
            and ranking.get("automatic_routing_enabled") is False
            and ranking.get("peer_metrics_independently_verified") is False
            and isinstance(ranking.get("ranked_peers"), list)
        )
        peers = ranking.get("ranked_peers")
        if not claims or not isinstance(peers, list):
            return _envelope(admit_any=False, fail_closed=True, reason="invalid_ranking", decisions=[],
                             state_unchanged=True)
        for peer in peers:
            if not isinstance(peer, dict) or not valid_peer_id(peer.get("peer_id")):
                return _envelope(admit_any=False, fail_closed=True, reason="invalid_ranking", decisions=[],
                                 state_unchanged=True)
            if "advisory_cost" in peer and not _finite_number(peer.get("advisory_cost")):
                return _envelope(admit_any=False, fail_closed=True, reason="non_finite_advisory",
                                 decisions=[], state_unchanged=True)
        decisions = []
        admit_any = False
        for index, peer in enumerate(peers):
            peer_id = peer["peer_id"]
            kwargs = {"advisory_cost": peer["advisory_cost"]} if "advisory_cost" in peer else {}
            decision = self.admission(
                peer_id, now_ms,
                verified=peer_id in verified_peer_ids,
                blocked=peer_id in blocked_peer_ids,
                **kwargs,
            )
            decision["advisory_rank"] = index
            decision["admission_basis"] = decision["reason"]
            decision["authenticated_claim_ignored"] = True
            admit_any = admit_any or decision["admit"] is True
            decisions.append(decision)
        return _envelope(admit_any=admit_any, fail_closed=not admit_any, reason="gated",
                         decisions=decisions, reputation_can_admit=False)

    def label_advisory_cost(self, cost: object) -> dict:
        """Hysteresis band for a score. Never quarantines and never admits."""
        if not _finite_number(cost):
            return _envelope(status="rejected", reason="non_finite_advisory", band=None,
                             quarantine_applied=False, can_admit=False, can_release=False)
        value = float(cost)
        if value >= self.policy.enter_threshold:
            band = "at_or_above_enter"
        elif value <= self.policy.exit_threshold:
            band = "at_or_below_exit"
        else:
            band = "hysteresis"
        return _envelope(status="advisory_only", reason=band, band=band, quarantine_applied=False,
                         can_admit=False, can_release=False)

    def label_advisory_metrics(self, metrics: object) -> dict:
        """Weight caller metrics into an advisory band. Malformed numbers fail closed."""
        if not isinstance(metrics, dict):
            return _envelope(status="rejected", reason="invalid_metrics", quarantine_applied=False, can_admit=False)
        required = ("latency_ms", "disconnects_10m", "duplicate_messages_10m", "delivery_success_bps")
        if any(type(metrics.get(key)) is not int or metrics[key] < 0 for key in required):
            return _envelope(status="rejected", reason="invalid_metrics", quarantine_applied=False, can_admit=False)
        if metrics["delivery_success_bps"] > 10000 or metrics["latency_ms"] > 600000:
            return _envelope(status="rejected", reason="metric_out_of_bounds", quarantine_applied=False, can_admit=False)
        weights = self.policy.weights
        cost = (
            metrics["latency_ms"] * weights["latency_ms"]
            + metrics["disconnects_10m"] * weights["disconnects"]
            + metrics["duplicate_messages_10m"] * weights["duplicates"]
            + (10000 - metrics["delivery_success_bps"]) * weights["delivery_shortfall"]
        )
        if not math.isfinite(cost):
            return _envelope(status="rejected", reason="non_finite_advisory", quarantine_applied=False, can_admit=False)
        labeled = self.label_advisory_cost(cost)
        labeled["advisory_cost"] = cost
        labeled["quarantine_applied"] = False
        labeled["can_admit"] = False
        return labeled

    def local_evidence(self) -> dict:
        """This object is not multi-host acceptance evidence."""
        return {
            "schema": EVIDENCE_SCHEMA,
            "scope": "local-only",
            "status": "NOT_MULTI_HOST_ACCEPTANCE",
            "multi_host_acceptance_evidence": False,
            "multi_host_measured": False,
            "live_trading_authorized": False,
            "live_execution_enabled": LIVE_EXECUTION_ENABLED,
            "automatic_routing_enabled": False,
            "reputation_can_admit": False,
            "release_gate_updated": False,
            "admission_closed": self._admission_closed,
            "blocked": [{
                "item": "multi-host trust acceptance",
                "status": "BLOCKED",
                "owner": "external/human",
            }],
            "active_ban_count": len(self._bans),
            "denylist_count": len(self._denylist),
        }

    def snapshot(self) -> dict:
        return {
            "schema": SCHEMA,
            "scope": "local-only",
            "multi_host_acceptance_evidence": False,
            "multi_host_measured": False,
            "live_trading_authorized": False,
            "live_execution_enabled": LIVE_EXECUTION_ENABLED,
            "reputation_can_admit": False,
            "watermark_ms": self._watermark_ms,
            "bans": [dict(self._bans[peer_id]) for peer_id in sorted(self._bans)],
            "cooldowns": [dict(self._cooldowns[peer_id]) for peer_id in sorted(self._cooldowns)],
            "denylist": [dict(self._denylist[peer_id]) for peer_id in sorted(self._denylist)],
            "release_audit": [dict(row) for row in self._release_audit],
            "events": [dict(row) for row in self._events],
            "sequence": self._sequence,
            "admission_closed": self._admission_closed,
        }

    def _upgrade(self, ban: dict, reason: str, now_ms: int, operator_id: str | None) -> None:
        if ban["severe"]:
            if reason in SEVERE_REASONS:
                ban["reason"] = reason
                ban["operator_id"] = operator_id
            return
        if reason in SEVERE_REASONS:
            ban["severe"] = True
            ban["reason"] = reason
            ban["expires_at_ms"] = None
            ban["operator_id"] = operator_id
            return
        ban["reason"] = reason
        ban["expires_at_ms"] = max(ban["expires_at_ms"], now_ms + self.policy.ttl_ms[reason])

    def _evict_one_expired(self, now_ms: int) -> bool:
        self._sweep_elapsed_cooldowns(now_ms)
        candidates = []
        for peer_id, ban in self._bans.items():
            expires = ban["expires_at_ms"]
            if ban["severe"] or expires is None or expires > now_ms:
                continue
            candidates.append((expires, peer_id))
        candidates.sort()
        for _expires, peer_id in candidates:
            if self._retire_expired_ban(peer_id, now_ms):
                return True
        return False

    def _retire_expired_ban(self, peer_id: str, now_ms: int) -> bool:
        ban = self._bans[peer_id]
        expires = ban["expires_at_ms"]
        until = expires + self.policy.cooldown_ms
        if until <= now_ms:
            del self._bans[peer_id]
            self._event("ttl_elapsed", peer_id=peer_id, now_ms=now_ms)
            return True
        if not self._cooldown_slot_available(peer_id, now_ms):
            return False
        del self._bans[peer_id]
        self._cooldowns[peer_id] = {
            "peer_id": peer_id,
            "until_ms": until,
            "source": "ttl_expiry",
            "prior_reason": ban["reason"],
        }
        self._event("ttl_expiry", peer_id=peer_id, now_ms=now_ms, until_ms=until)
        return True

    def _cooldown_slot_available(self, peer_id: str, now_ms: int) -> bool:
        self._sweep_elapsed_cooldowns(now_ms)
        if peer_id in self._cooldowns:
            return True
        return len(self._cooldowns) < self.policy.max_entries

    def _sweep_elapsed_cooldowns(self, now_ms: int) -> None:
        elapsed = sorted(peer_id for peer_id, row in self._cooldowns.items() if row["until_ms"] <= now_ms)
        for peer_id in elapsed:
            del self._cooldowns[peer_id]
            self._event("cooldown_elapsed", peer_id=peer_id, now_ms=now_ms)

    def _restriction(self, peer_id: str, now_ms: int) -> str | None:
        if peer_id in self._denylist:
            return "capacity_rejected"
        ban = self._bans.get(peer_id)
        if ban is not None:
            expires = ban["expires_at_ms"]
            if ban["severe"] or expires is None or expires > now_ms:
                return "quarantined"
            if now_ms < expires + self.policy.cooldown_ms:
                return "cooldown"
        cooldown = self._cooldowns.get(peer_id)
        if cooldown is not None and now_ms < cooldown["until_ms"]:
            return "cooldown"
        return None

    def _trigger(self, peer_id: str) -> str | None:
        if peer_id in self._denylist:
            return self._denylist[peer_id]["reason"]
        ban = self._bans.get(peer_id)
        if ban is not None:
            return ban["reason"]
        cooldown = self._cooldowns.get(peer_id)
        if cooldown is not None:
            return cooldown["prior_reason"]
        return None

    def _reject_inputs(self, peer_id: object, now_ms: object) -> dict | None:
        if not valid_peer_id(peer_id):
            return _envelope(admit=False, recorded=False, released=False, fail_closed=True,
                             reason="malformed_peer_id", peer_id=None, state_unchanged=True)
        return self._reject_time(now_ms, peer_id)

    def _reject_time(self, now_ms: object, peer_id: object = None) -> dict | None:
        status = self._time_status(now_ms)
        if status is None:
            return None
        return _envelope(admit=False, recorded=False, released=False, fail_closed=True, reason=status,
                         peer_id=peer_id if valid_peer_id(peer_id) else None, state_unchanged=True)

    def _time_status(self, now_ms: object) -> str | None:
        if type(now_ms) is not int or now_ms < 0 or now_ms > MAX_TIME_MS:
            return "malformed_timestamp"
        if self._watermark_ms is not None and now_ms < self._watermark_ms:
            return "clock_regression"
        return None

    def _event(self, kind: str, **fields) -> None:
        self._events.append({"kind": kind, **fields})
        if len(self._events) > MAX_EVENTS:
            del self._events[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claim-multi-host", action="store_true")
    args = parser.parse_args(argv)
    if args.claim_multi_host:
        print(json.dumps({
            "ok": False,
            "reason": "multi_host_claim_rejected",
            "multi_host_acceptance_evidence": False,
            "live_trading_authorized": False,
            "live_execution_enabled": False,
        }, sort_keys=True))
        return 2
    print(json.dumps(PeerQuarantine().local_evidence(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
