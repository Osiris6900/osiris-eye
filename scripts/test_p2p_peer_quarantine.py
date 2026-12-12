"""Local quarantine denies. Advisory rank never admits."""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from p2p_network_intelligence import advise
from p2p_peer_quarantine import (
    LIVE_EXECUTION_ENABLED,
    DEFAULT_WEIGHTS,
    PeerQuarantine,
    QuarantinePolicy,
    QuarantinePolicyError,
    load_policy,
    main,
)


def claimed(name, latency=30, delivery=9990, disconnects=0, duplicates=0):
    return {
        "peer_id": name,
        "latency_ms": latency,
        "delivery_success_bps": delivery,
        "disconnects_10m": disconnects,
        "duplicate_messages_10m": duplicates,
        "authenticated": True,
    }


def policy(**overrides):
    payload = {
        "max_entries": 2,
        "max_denylist": 1,
        "max_release_audit": 4,
        "cooldown_ms": 1_000,
        "ttl_ms": {"malformed_message_flood": 500, "stale_heartbeat": 100},
        "enter_threshold": 1000,
        "exit_threshold": 200,
        "weights": dict(DEFAULT_WEIGHTS),
    }
    payload.update(overrides)
    return load_policy(payload)


def ranking(*peers):
    return advise({"schema": "osiris.p2p_network_intelligence.v1", "peers": list(peers)})


class AdvisoryAdmissionTests(unittest.TestCase):
    def test_ranking_never_admits_unverified_or_quarantined_peer(self):
        ranked = ranking(claimed("peer-a", 1), claimed("peer-b", 5000), claimed("peer-c", 40))
        self.assertEqual(ranked["status"], "advisory_only")
        self.assertLess(ranked["ranked_peers"][0]["advisory_cost"], ranked["ranked_peers"][1]["advisory_cost"])
        machine = PeerQuarantine()
        before = machine.snapshot()
        unverified = machine.gate_advisory(
            ranked, 5_000, verified_peer_ids=frozenset(), blocked_peer_ids=frozenset(),
        )
        self.assertFalse(unverified["admit_any"])
        self.assertFalse(unverified["reputation_can_admit"])
        self.assertFalse(unverified["multi_host_acceptance_evidence"])
        self.assertEqual([row["reason"] for row in unverified["decisions"]], ["unverified", "unverified", "unverified"])
        self.assertTrue(all(row["admit"] is False and row["authenticated_claim_ignored"] is True for row in unverified["decisions"]))
        self.assertEqual(unverified["decisions"][0]["advisory_rank"], 0)
        self.assertNotEqual(unverified["decisions"][0]["admission_basis"], "advisory_rank")
        self.assertEqual(machine.snapshot()["bans"], before["bans"])

        placed = machine.quarantine("peer-a", "invalid_signature", 5_000)
        self.assertFalse(placed["admit"])
        self.assertFalse(placed["reputation_can_admit"])
        gated = machine.gate_advisory(
            ranked, 6_000,
            verified_peer_ids=frozenset({"peer-a", "peer-b", "peer-c"}),
            blocked_peer_ids=frozenset({"peer-c"}),
        )
        by_id = {row["peer_id"]: row for row in gated["decisions"]}
        self.assertFalse(by_id["peer-a"]["admit"])
        self.assertEqual(by_id["peer-a"]["reason"], "quarantined")
        self.assertFalse(by_id["peer-c"]["admit"])
        self.assertEqual(by_id["peer-c"]["reason"], "blocked")
        self.assertTrue(by_id["peer-b"]["admit"])
        self.assertEqual(by_id["peer-b"]["admission_basis"], "verified_not_restricted")
        self.assertFalse(by_id["peer-b"]["reputation_can_admit"])
        self.assertFalse(by_id["peer-b"]["admission_granted_by_reputation"])
        self.assertFalse(by_id["peer-b"]["live_trading_authorized"])

    def test_ranking_that_claims_authority_admits_nobody(self):
        ranked = ranking(claimed("peer-a"))
        machine = PeerQuarantine()
        before = machine.snapshot()
        ranked["live_trading_authorized"] = True
        claimed_live = machine.gate_advisory(
            ranked, 1, verified_peer_ids=frozenset({"peer-a"}), blocked_peer_ids=frozenset(),
        )
        self.assertEqual(claimed_live["reason"], "invalid_ranking")
        self.assertFalse(claimed_live["admit_any"])
        self.assertEqual(claimed_live["decisions"], [])
        ranked["live_trading_authorized"] = False
        ranked["automatic_routing_enabled"] = True
        claimed_route = machine.gate_advisory(
            ranked, 1, verified_peer_ids=frozenset({"peer-a"}), blocked_peer_ids=frozenset(),
        )
        self.assertEqual(claimed_route["reason"], "invalid_ranking")
        ranked["automatic_routing_enabled"] = False
        ranked["peer_metrics_independently_verified"] = True
        claimed_verified = machine.gate_advisory(
            ranked, 1, verified_peer_ids=frozenset({"peer-a"}), blocked_peer_ids=frozenset(),
        )
        self.assertEqual(claimed_verified["reason"], "invalid_ranking")
        ranked["peer_metrics_independently_verified"] = False
        ranked["ranked_peers"][0]["advisory_cost"] = float("nan")
        poisoned = machine.gate_advisory(
            ranked, 1, verified_peer_ids=frozenset({"peer-a"}), blocked_peer_ids=frozenset(),
        )
        self.assertEqual(poisoned["reason"], "non_finite_advisory")
        self.assertFalse(poisoned["admit_any"])
        self.assertEqual(machine.snapshot(), before)

    def test_finite_score_does_not_release_or_admit(self):
        machine = PeerQuarantine(policy())
        machine.quarantine("peer-a", "stale_heartbeat", 0)
        before = machine.snapshot()
        low = machine.label_advisory_cost(0)
        high = machine.label_advisory_cost(50_000)
        middle = machine.label_advisory_cost(500)
        self.assertEqual(low["band"], "at_or_below_exit")
        self.assertEqual(high["band"], "at_or_above_enter")
        self.assertEqual(middle["band"], "hysteresis")
        for labeled in (low, high, middle):
            self.assertFalse(labeled["quarantine_applied"])
            self.assertFalse(labeled["can_admit"])
            self.assertFalse(labeled["can_release"])
        self.assertEqual(machine.snapshot(), before)
        denied = machine.admission("peer-a", 0, verified=True, blocked=False, advisory_cost=0)
        self.assertFalse(denied["admit"])
        self.assertEqual(denied["reason"], "quarantined")
        metrics = machine.label_advisory_metrics({
            "latency_ms": True,
            "disconnects_10m": 0,
            "duplicate_messages_10m": 0,
            "delivery_success_bps": 9990,
        })
        self.assertEqual(metrics["reason"], "invalid_metrics")
        self.assertFalse(metrics["can_admit"])
        self.assertEqual(machine.snapshot()["bans"], before["bans"])


class QuarantineMachineTests(unittest.TestCase):
    def test_triggers_ttl_cooldown_and_severe_stickiness(self):
        machine = PeerQuarantine(policy())
        for reason in ("invalid_signature", "eclipse_sybil_suspicion", "malformed_message_flood",
                       "equivocation", "stale_heartbeat"):
            self.assertFalse(machine.quarantine("peer-" + reason[:12], reason, 0)["admit"])
        machine = PeerQuarantine(policy())
        placed = machine.quarantine("peer-a", "stale_heartbeat", 0)
        self.assertEqual(placed["reason"], "quarantined")
        self.assertEqual(machine.snapshot()["bans"][0]["expires_at_ms"], 100)
        self.assertEqual(
            machine.admission("peer-a", 99, verified=True, blocked=False)["reason"], "quarantined",
        )
        self.assertEqual(
            machine.admission("peer-a", 100, verified=True, blocked=False)["reason"], "cooldown",
        )
        expired = machine.expire_due(100)
        self.assertEqual(expired["expired"], ["peer-a"])
        self.assertEqual(machine.snapshot()["cooldowns"][0]["until_ms"], 1_100)
        self.assertFalse(machine.label_advisory_cost(0)["can_release"])
        self.assertEqual(
            machine.admission("peer-a", 1_099, verified=True, blocked=False, advisory_cost=0)["reason"],
            "cooldown",
        )
        released = machine.admission("peer-a", 1_100, verified=True, blocked=False, advisory_cost=0)
        self.assertTrue(released["admit"])
        self.assertEqual(released["reason"], "verified_not_restricted")
        self.assertFalse(released["reputation_can_admit"])
        self.assertEqual(
            machine.admission("peer-a", 1_100, verified=False, blocked=False)["reason"], "unverified",
        )
        again = PeerQuarantine(policy())
        again.quarantine("peer-a", "invalid_signature", 0)
        sweep = again.expire_due(10**12)
        self.assertEqual(sweep["expired"], [])
        self.assertEqual(again.snapshot()["bans"][0]["reason"], "invalid_signature")
        self.assertFalse(again.admission("peer-a", 10**12, verified=True, blocked=False)["admit"])

    def test_hysteresis_reentry_does_not_shorten_a_longer_ttl(self):
        machine = PeerQuarantine(policy())
        machine.quarantine("peer-a", "malformed_message_flood", 0)
        machine.quarantine("peer-a", "stale_heartbeat", 100)
        self.assertEqual(machine.snapshot()["bans"][0]["expires_at_ms"], 500)
        machine.quarantine("peer-a", "equivocation", 200)
        ban = machine.snapshot()["bans"][0]
        self.assertTrue(ban["severe"])
        self.assertIsNone(ban["expires_at_ms"])
        self.assertEqual(ban["reason"], "equivocation")
        machine.quarantine("peer-a", "stale_heartbeat", 300)
        self.assertEqual(machine.snapshot()["bans"][0]["reason"], "equivocation")
        self.assertEqual(machine.expire_due(10**12)["expired"], [])

    def test_requarantine_during_cooldown(self):
        machine = PeerQuarantine(policy())
        machine.quarantine("peer-a", "stale_heartbeat", 0)
        machine.expire_due(100)
        self.assertEqual(machine.admission("peer-a", 150, verified=True, blocked=False)["reason"], "cooldown")
        machine.quarantine("peer-a", "malformed_message_flood", 150)
        ban = machine.snapshot()["bans"][0]
        self.assertEqual(ban["reason"], "malformed_message_flood")
        self.assertEqual(ban["expires_at_ms"], 650)
        self.assertEqual(machine.snapshot()["cooldowns"], [])
        self.assertEqual(machine.admission("peer-a", 150, verified=True, blocked=False)["reason"], "quarantined")

    def test_capacity_keeps_active_severe_bans(self):
        machine = PeerQuarantine(policy())
        machine.quarantine("peer-a", "invalid_signature", 0)
        machine.quarantine("peer-b", "eclipse_sybil_suspicion", 0)
        third = machine.quarantine("peer-c", "equivocation", 0)
        self.assertEqual(third["reason"], "capacity_rejected")
        self.assertTrue(third["recorded"])
        self.assertFalse(third["admit"])
        self.assertEqual([row["peer_id"] for row in machine.snapshot()["bans"]], ["peer-a", "peer-b"])
        fourth = machine.quarantine("peer-d", "operator", 0, operator_id="operator-1")
        self.assertEqual(fourth["reason"], "capacity_fail_closed")
        self.assertFalse(fourth["recorded"])
        self.assertTrue(machine.snapshot()["admission_closed"])
        self.assertEqual([row["peer_id"] for row in machine.snapshot()["bans"]], ["peer-a", "peer-b"])
        self.assertEqual([row["peer_id"] for row in machine.snapshot()["denylist"]], ["peer-c"])
        for peer_id, reason in (("peer-a", "quarantined"), ("peer-b", "quarantined"), ("peer-c", "capacity_rejected")):
            decision = machine.admission(peer_id, 0, verified=True, blocked=False, advisory_cost=0)
            self.assertFalse(decision["admit"])
            self.assertEqual(decision["reason"], reason)
        closed = machine.admission("peer-z", 0, verified=True, blocked=False, advisory_cost=0)
        self.assertFalse(closed["admit"])
        self.assertEqual(closed["reason"], "capacity_fail_closed")
        released = machine.release("peer-a", 10, operator_id="operator-1", release_reason="reviewed")
        self.assertTrue(released["released"])
        self.assertFalse(released["admit"])
        self.assertTrue(machine.snapshot()["admission_closed"])
        still = machine.admission("peer-z", 10, verified=True, blocked=False)
        self.assertEqual(still["reason"], "capacity_fail_closed")
        self.assertIn("peer-b", [row["peer_id"] for row in machine.snapshot()["bans"]])

    def test_expired_ttl_is_evicted_before_a_severe_ban(self):
        machine = PeerQuarantine(policy())
        machine.quarantine("peer-a", "invalid_signature", 0)
        machine.quarantine("peer-b", "stale_heartbeat", 0)
        added = machine.quarantine("peer-c", "equivocation", 100)
        self.assertEqual(added["reason"], "quarantined")
        self.assertFalse(machine.snapshot()["admission_closed"])
        bans = {row["peer_id"]: row for row in machine.snapshot()["bans"]}
        self.assertEqual(bans["peer-a"]["reason"], "invalid_signature")
        self.assertEqual(bans["peer-c"]["reason"], "equivocation")
        self.assertNotIn("peer-b", bans)
        self.assertEqual(machine.snapshot()["cooldowns"][0]["peer_id"], "peer-b")
        self.assertEqual(machine.admission("peer-b", 100, verified=True, blocked=False)["reason"], "cooldown")
        self.assertEqual(machine.admission("peer-a", 100, verified=True, blocked=False)["reason"], "quarantined")
        fresh = machine.admission("peer-z", 100, verified=True, blocked=False)
        self.assertTrue(fresh["admit"])
        self.assertFalse(fresh["reputation_can_admit"])

    def test_equal_expiry_evicts_the_lower_peer_id(self):
        machine = PeerQuarantine(policy())
        machine.quarantine("peer-b", "stale_heartbeat", 0)
        machine.quarantine("peer-a", "stale_heartbeat", 0)
        machine.quarantine("peer-c", "invalid_signature", 100)
        bans = [row["peer_id"] for row in machine.snapshot()["bans"]]
        self.assertEqual(bans, ["peer-b", "peer-c"])
        self.assertEqual(machine.snapshot()["cooldowns"][0]["peer_id"], "peer-a")

    def test_manual_release_audit_and_refusals(self):
        machine = PeerQuarantine(policy(max_release_audit=1))
        machine.quarantine("peer-a", "invalid_signature", 0)
        machine.quarantine("peer-b", "equivocation", 0)
        before = machine.snapshot()
        missing = machine.release("peer-a", 10, operator_id="", release_reason="reviewed")
        self.assertEqual(missing["reason"], "malformed_operator_id")
        blank = machine.release("peer-a", 10, operator_id="operator-1", release_reason="  ")
        self.assertEqual(blank["reason"], "malformed_release_reason")
        self.assertEqual(machine.snapshot(), before)
        first = machine.release("peer-a", 10, operator_id="operator-1", release_reason="reviewed signature")
        self.assertFalse(first["admit"])
        self.assertEqual(first["reason"], "cooldown")
        audit = first["audit"]
        self.assertEqual(audit["schema"], "osiris.peer_quarantine.release.v1")
        self.assertEqual(audit["sequence"], 1)
        self.assertEqual(audit["operator_id"], "operator-1")
        self.assertEqual(audit["prior_reason"], "invalid_signature")
        self.assertTrue(audit["prior_severe"])
        self.assertEqual(audit["prior_record"], "ban")
        self.assertEqual(audit["release_reason"], "reviewed signature")
        self.assertEqual(len(machine.snapshot()["release_audit"]), 1)
        second = machine.release("peer-b", 10, operator_id="operator-1", release_reason="next")
        self.assertEqual(second["reason"], "release_audit_full")
        self.assertFalse(second["released"])
        self.assertIn("peer-b", [row["peer_id"] for row in machine.snapshot()["bans"]])
        self.assertEqual(len(machine.snapshot()["release_audit"]), 1)
        self.assertEqual(
            machine.admission("peer-a", 10, verified=True, blocked=False)["reason"], "cooldown",
        )
        self.assertEqual(
            machine.admission("peer-a", 1_010, verified=True, blocked=False)["reason"], "verified_not_restricted",
        )
        self.assertEqual(
            machine.admission("peer-a", 1_010, verified=False, blocked=False)["reason"], "unverified",
        )

    def test_release_does_not_drop_a_ban_when_cooldown_is_full(self):
        machine = PeerQuarantine(policy(max_entries=1, max_denylist=1))
        machine.quarantine("peer-a", "stale_heartbeat", 0)
        machine.expire_due(100)
        machine.quarantine("peer-b", "invalid_signature", 100)
        before_audit = list(machine.snapshot()["release_audit"])
        refused = machine.release("peer-b", 100, operator_id="operator-1", release_reason="try")
        self.assertEqual(refused["reason"], "cooldown_capacity_fail_closed")
        self.assertFalse(refused["released"])
        self.assertEqual([row["peer_id"] for row in machine.snapshot()["bans"]], ["peer-b"])
        self.assertEqual(machine.snapshot()["cooldowns"][0]["peer_id"], "peer-a")
        self.assertEqual(machine.snapshot()["release_audit"], before_audit)
        self.assertEqual(machine.admission("peer-b", 100, verified=True, blocked=False)["reason"], "quarantined")

    def test_denylist_release_is_audited_and_does_not_expire(self):
        machine = PeerQuarantine(policy(max_entries=1))
        machine.quarantine("peer-a", "invalid_signature", 0)
        parked = machine.quarantine("peer-b", "stale_heartbeat", 0)
        self.assertEqual(parked["reason"], "capacity_rejected")
        self.assertEqual(machine.expire_due(10**6)["expired"], [])
        self.assertIn("peer-b", [row["peer_id"] for row in machine.snapshot()["denylist"]])
        self.assertEqual(machine.admission("peer-b", 10**6, verified=True, blocked=False)["reason"], "capacity_rejected")
        released = machine.release("peer-b", 10**6, operator_id="operator-1", release_reason="capacity review")
        self.assertEqual(released["audit"]["prior_record"], "denylist")
        self.assertEqual(released["audit"]["prior_reason"], "stale_heartbeat")
        self.assertFalse(released["admit"])
        self.assertEqual(machine.admission("peer-a", 10**6, verified=True, blocked=False)["reason"], "quarantined")

    def test_malformed_inputs_and_clock_regression_fail_closed(self):
        machine = PeerQuarantine(policy())
        machine.quarantine("peer-a", "equivocation", 50)
        before = machine.snapshot()
        for bad in ("", " ", "peer a", "x" * 129, None, 1, True, ".peer", "peer/a"):
            result = machine.quarantine(bad, "invalid_signature", 50)
            self.assertEqual(result["reason"], "malformed_peer_id")
            self.assertFalse(result["admit"])
        self.assertEqual(machine.snapshot(), before)
        for bad_time in (-1, True, 1.0, None, 2**53, float("nan"), float("inf")):
            result = machine.admission("peer-z", bad_time, verified=True, blocked=False)
            self.assertEqual(result["reason"], "malformed_timestamp")
            self.assertFalse(result["admit"])
        self.assertEqual(machine.snapshot(), before)
        regressed = machine.quarantine("peer-b", "equivocation", 49)
        self.assertEqual(regressed["reason"], "clock_regression")
        self.assertEqual(machine.snapshot(), before)
        non_finite = machine.admission("peer-z", 50, verified=True, blocked=False, advisory_cost=float("inf"))
        self.assertEqual(non_finite["reason"], "non_finite_advisory")
        self.assertFalse(non_finite["admit"])
        self.assertEqual(machine.snapshot(), before)
        flagged = machine.admission("peer-z", 50, verified="yes", blocked=False)
        self.assertEqual(flagged["reason"], "malformed_admission_input")
        unknown = machine.quarantine("peer-b", "trusted", 50)
        self.assertEqual(unknown["reason"], "unknown_reason")
        unexpected = machine.quarantine("peer-b", "invalid_signature", 50, operator_id="operator-1")
        self.assertEqual(unexpected["reason"], "unexpected_operator_id")
        self.assertEqual(machine.snapshot(), before)
        allowed = machine.admission("peer-z", 50, verified=True, blocked=False, advisory_cost=10**9)
        self.assertTrue(allowed["admit"])
        self.assertFalse(allowed["reputation_can_admit"])
        self.assertEqual(allowed["live_execution_enabled"], False)

    def test_policy_rejects_non_finite_thresholds_and_weights(self):
        self.assertIs(LIVE_EXECUTION_ENABLED, False)
        self.assertFalse(PeerQuarantine().local_evidence()["multi_host_acceptance_evidence"])
        self.assertEqual(PeerQuarantine().local_evidence()["status"], "NOT_MULTI_HOST_ACCEPTANCE")
        self.assertFalse(PeerQuarantine().local_evidence()["release_gate_updated"])
        self.assertFalse(PeerQuarantine().local_evidence()["live_execution_enabled"])
        base = {
            "max_entries": 2,
            "max_denylist": 1,
            "max_release_audit": 4,
            "cooldown_ms": 1_000,
            "ttl_ms": {"malformed_message_flood": 500, "stale_heartbeat": 100},
            "enter_threshold": 1000,
            "exit_threshold": 200,
            "weights": dict(DEFAULT_WEIGHTS),
        }
        nan_weights = dict(DEFAULT_WEIGHTS)
        nan_weights["latency_ms"] = float("nan")
        inf_weights = dict(DEFAULT_WEIGHTS)
        inf_weights["disconnects"] = float("inf")
        cases = [
            ("weights", nan_weights, "non_finite_weight"),
            ("weights", inf_weights, "non_finite_weight"),
            ("enter_threshold", float("nan"), "non_finite_threshold"),
            ("exit_threshold", float("inf"), "non_finite_threshold"),
            ("enter_threshold", 200, "hysteresis_inverted"),
            ("exit_threshold", 1000, "hysteresis_inverted"),
            ("max_entries", True, "max_entries"),
            ("cooldown_ms", 1.5, "cooldown_ms"),
            ("ttl_ms", {"invalid_signature": 10, "stale_heartbeat": 100}, "severe_ttl"),
        ]
        for key, value, code in cases:
            payload = dict(base)
            payload[key] = value
            with self.assertRaises(QuarantinePolicyError) as caught:
                load_policy(payload)
            self.assertIn(code, str(caught.exception))
        with self.assertRaises(QuarantinePolicyError):
            QuarantinePolicy(
                max_entries=2, max_denylist=1, max_release_audit=4, cooldown_ms=1000,
                ttl_ms={"malformed_message_flood": 500, "stale_heartbeat": 100},
                enter_threshold=float("nan"), exit_threshold=1,
                weights=dict(DEFAULT_WEIGHTS),
            )

    def test_same_operations_are_deterministic(self):
        def run():
            machine = PeerQuarantine(policy())
            machine.quarantine("peer-b", "stale_heartbeat", 0)
            machine.quarantine("peer-a", "invalid_signature", 0)
            machine.quarantine("peer-a", "malformed_message_flood", 10)
            machine.expire_due(100)
            machine.release("peer-b", 100, operator_id="operator-1", release_reason="heartbeat reviewed")
            machine.admission("peer-a", 100, verified=True, blocked=False, advisory_cost=5)
            machine.admission("peer-z", 100, verified=False, blocked=False, advisory_cost=0)
            machine.label_advisory_cost(10)
            machine.label_advisory_metrics({
                "latency_ms": 20,
                "disconnects_10m": 1,
                "duplicate_messages_10m": 0,
                "delivery_success_bps": 9900,
            })
            return machine.snapshot()

        left = json.dumps(run(), sort_keys=True, allow_nan=False)
        right = json.dumps(run(), sort_keys=True, allow_nan=False)
        self.assertEqual(left, right)
        self.assertNotIn("NaN", left)

    def test_operator_quarantine_and_evidence_command(self):
        machine = PeerQuarantine(policy())
        refused = machine.quarantine("peer-a", "operator", 0)
        self.assertEqual(refused["reason"], "malformed_operator_id")
        self.assertEqual(machine.snapshot()["bans"], [])
        placed = machine.quarantine("peer-a", "operator", 0, operator_id="operator-1")
        self.assertFalse(placed["admit"])
        self.assertEqual(machine.snapshot()["bans"][0]["operator_id"], "operator-1")
        evidence = machine.local_evidence()
        self.assertFalse(evidence["multi_host_measured"])
        self.assertEqual(evidence["scope"], "local-only")
        self.assertEqual(evidence["blocked"][0]["status"], "BLOCKED")
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main([]), 0)
            self.assertEqual(main(["--claim-multi-host"]), 2)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertFalse(lines[0]["multi_host_acceptance_evidence"])
        self.assertEqual(lines[1]["reason"], "multi_host_claim_rejected")


if __name__ == "__main__":
    unittest.main()
