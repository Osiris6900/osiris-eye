"""Negative tests for the #366/#405 matrix-row evidence validator.

Every bundle here is a SYNTHETIC fixture (``"synthetic": true``) built to
exercise validator logic. None of it is real second-host evidence, and the
validator must refuse to credit any of it without ``allow_synthetic``.
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from check_second_host_matrix_evidence import evaluate

GIT = "0123456789abcdef0123456789abcdef01234567"
BIN = "0123456789abcdef" * 4
PEER_A = "12D3KooWSyntheticPeerAaaaaaaaaaaaaaaaaaaaaaaaaaa"
PEER_B = "12D3KooWSyntheticPeerBbbbbbbbbbbbbbbbbbbbbbbbbbb"
PEER_C = "12D3KooWSyntheticPeerCcccccccccccccccccccccccccc"
PEER_RELAY = "12D3KooWSyntheticRelayRrrrrrrrrrrrrrrrrrrrrrrrrr"


def overlay_bundle():
    """Synthetic row-1 overlay capture, shaped like second_host_evidence.sh."""
    return {
        "schema": "osiris.second-host-evidence.v1",
        "synthetic": True,
        "captured_at_utc": "20261222T000000Z",
        "classification": "tailscale-overlay-candidate",
        "result": "peer-connected",
        "live_trading_authorized": False,
        "paper_only": True,
        "host": {"hostname": "synthetic-host-a", "uname": "Linux synthetic",
                 "tailscale_ipv4": "100.64.0.2"},
        "git_head": GIT,
        "binary_sha256": BIN,
        "peer_id": PEER_A,
        "listener_address": f"/ip4/100.64.0.2/tcp/4001/p2p/{PEER_A}",
        "bootstrap_peer": f"/ip4/100.64.0.3/tcp/4001/p2p/{PEER_B}",
        "peer_connected_count": 1,
        "connection_relayed": "false",
        "health_ok": 1,
    }


def public_hosts(nat_a="none", nat_b="symmetric"):
    return [
        {"host_id": "host-a", "peer_id": PEER_A, "git_head": GIT,
         "binary_sha256": BIN, "nat_type": nat_a,
         "address": f"/ip4/45.33.32.10/tcp/4001/p2p/{PEER_A}"},
        {"host_id": "host-b", "peer_id": PEER_B, "git_head": GIT,
         "binary_sha256": BIN, "nat_type": nat_b,
         "address": f"/ip4/45.33.32.20/tcp/4001/p2p/{PEER_B}"},
    ]


def public_bundle(**extra):
    bundle = {
        "schema": "osiris.second-host-evidence.v1",
        "synthetic": True,
        "captured_at_utc": "2026-12-22T00:00:00Z",
        "classification": "cross-host-candidate",
        "result": "peer-connected",
        "live_trading_authorized": False,
        "paper_only": True,
        "hosts": public_hosts(),
        "git_head": GIT,
        "binary_sha256": BIN,
        "peer_id": PEER_A,
        "bootstrap_peer": f"/ip4/45.33.32.20/tcp/4001/p2p/{PEER_B}",
        "peer_connected_count": 1,
        "connection_relayed": "false",
        "envelope_digest_match": True,
    }
    bundle.update(extra)
    return bundle


class MatrixValidatorTests(unittest.TestCase):
    def credited(self, bundle):
        return evaluate(bundle, allow_synthetic=True)["credited_rows"]

    def test_overlay_bundle_credits_row1_only(self):
        verdict = evaluate(overlay_bundle(), allow_synthetic=True)
        self.assertEqual(verdict["credited_rows"], [1])
        self.assertEqual(verdict["rows"]["1"]["scope"], "overlay")
        self.assertEqual(verdict["network_class_derived"], "overlay")

    def test_overlay_rejected_for_rows_3_4_5(self):
        verdict = evaluate(overlay_bundle(), allow_synthetic=True)
        for row in ("3", "4", "5"):
            self.assertFalse(verdict["rows"][row]["credited"], row)
            self.assertTrue(any("requires_public_internet_path" in r
                                for r in verdict["rows"][row]
                                ["reasons_not_credited"]), row)

    def test_claimed_cross_host_downgraded_by_overlay_address(self):
        bundle = overlay_bundle()
        bundle["classification"] = "cross-host-candidate"  # claim lies
        verdict = evaluate(bundle, allow_synthetic=True)
        self.assertEqual(verdict["network_class_derived"], "overlay")
        self.assertEqual(verdict["credited_rows"], [1])

    def test_loopback_rejected_for_cross_host_and_rows_3_5(self):
        bundle = overlay_bundle()
        bundle["classification"] = "loopback"
        bundle["listener_address"] = f"/ip4/127.0.0.1/tcp/4001/p2p/{PEER_A}"
        bundle["bootstrap_peer"] = f"/ip4/127.0.0.1/tcp/4002/p2p/{PEER_B}"
        self.assertEqual(self.credited(bundle), [])

    def test_single_node_rejected_for_every_cross_host_row(self):
        bundle = overlay_bundle()
        bundle.update(classification="single-node", result="single-node-healthy",
                      bootstrap_peer="", peer_connected_count=0,
                      connection_relayed="not-observed")
        self.assertEqual(self.credited(bundle), [])

    def test_missing_fields_fail_closed(self):
        for field in ("binary_sha256", "git_head", "captured_at_utc",
                      "peer_id", "live_trading_authorized"):
            bundle = overlay_bundle()
            del bundle[field]
            self.assertEqual(self.credited(bundle), [], field)
        bundle = overlay_bundle()
        bundle["connection_relayed"] = "not-observed"
        self.assertEqual(self.credited(bundle), [])
        bundle = overlay_bundle()
        bundle["binary_sha256"] = "unavailable"
        self.assertEqual(self.credited(bundle), [])

    def test_live_trading_authorized_true_rejects_everything(self):
        bundle = public_bundle(live_trading_authorized=True)
        self.assertEqual(self.credited(bundle), [])

    def test_synthetic_never_credits_without_explicit_allow(self):
        verdict = evaluate(overlay_bundle())  # no allow_synthetic
        self.assertEqual(verdict["credited_rows"], [])
        self.assertIn("synthetic_fixture_not_real_evidence",
                      verdict["rows"]["1"]["reasons_not_credited"])

    def test_public_relay_bundle_can_credit_row3(self):
        bundle = public_bundle(
            connection_relayed="true", e2ee_enabled=True,
            connections=[{"from_peer_id": PEER_B, "to_peer_id": PEER_A,
                          "relay_peer_id": PEER_RELAY, "relayed": True,
                          "address": "/ip4/45.33.32.50/tcp/4001/p2p-circuit"}])
        credited = self.credited(bundle)
        self.assertIn(3, credited)
        self.assertNotIn(1, credited)  # relayed is not a direct row-1 path
        bundle["e2ee_enabled"] = False
        self.assertNotIn(3, self.credited(bundle))

    def test_hole_punch_requires_both_nat_and_upgrade(self):
        bundle = public_bundle(relay_reservation=True,
                               direct_connection_upgrade=True)
        bundle["hosts"] = public_hosts(nat_a="full-cone", nat_b="symmetric")
        self.assertIn(4, self.credited(bundle))
        bundle["direct_connection_upgrade"] = False
        self.assertNotIn(4, self.credited(bundle))

    def test_mesh_requires_three_hosts_and_complete_deliveries(self):
        bundle = public_bundle(duplicates_accepted=0, deliveries=[
            {"publisher_peer_id": p, "digest_match": True,
             "received_by_peer_ids": [q for q in (PEER_A, PEER_B, PEER_C)
                                      if q != p]}
            for p in (PEER_A, PEER_B, PEER_C)])
        bundle["hosts"] = public_hosts() + [
            {"host_id": "host-c", "peer_id": PEER_C, "git_head": GIT,
             "binary_sha256": BIN, "nat_type": "none",
             "address": f"/ip4/45.33.32.30/tcp/4001/p2p/{PEER_C}"}]
        self.assertIn(5, self.credited(bundle))
        short = copy.deepcopy(bundle)
        short["deliveries"] = short["deliveries"][:2]
        self.assertNotIn(5, self.credited(short))

    def test_overclaimed_rows_reported(self):
        bundle = overlay_bundle()
        bundle["claimed_rows"] = [1, 3, 4, 5]
        verdict = evaluate(bundle, allow_synthetic=True)
        self.assertEqual(verdict["overclaimed_rows"], [3, 4, 5])


    def test_placeholder_digests_and_nested_live_flag_reject(self):
        bundle = public_bundle(git_head="3" * 40)
        bundle["hosts"] = [dict(h, git_head="3" * 40)
                           for h in bundle["hosts"]]
        self.assertEqual(self.credited(bundle), [])
        bundle = public_bundle()
        bundle["hosts"][0]["live_trading_authorized"] = True
        self.assertEqual(self.credited(bundle), [])
        bundle = public_bundle(captured_at_utc="2999-01-01T00:00:00Z")
        self.assertEqual(self.credited(bundle), [])

    def test_same_identity_cannot_be_renamed_into_many_hosts(self):
        bundle = public_bundle()
        bundle["hosts"][1]["host_fingerprint"] = "same-machine"
        bundle["hosts"][0]["host_fingerprint"] = "same-machine"
        self.assertEqual(self.credited(bundle), [])
        bundle = public_bundle()
        bundle["hosts"][1]["peer_id"] = PEER_A
        self.assertEqual(self.credited(bundle), [])

    def test_relay_must_be_distinct_third_peer(self):
        bundle = public_bundle(
            connection_relayed="true", e2ee_enabled=True,
            connections=[{"from_peer_id": PEER_B, "to_peer_id": PEER_A,
                          "relay_peer_id": PEER_A, "relayed": True,
                          "address": "/ip4/45.33.32.10/tcp/4001/p2p-circuit"}])
        self.assertNotIn(3, self.credited(bundle))

    def test_mesh_deliveries_must_name_declared_host_peers(self):
        bundle = public_bundle(duplicates_accepted=0, deliveries=[
            {"publisher_peer_id": p, "digest_match": True,
             "received_by_peer_ids": [q for q in (PEER_A, PEER_B, PEER_C)
                                      if q != p]}
            for p in (PEER_A, PEER_B, PEER_C)])
        bundle["hosts"] = public_hosts() + [
            {"host_id": "host-c", "peer_id": PEER_C, "git_head": GIT,
             "binary_sha256": BIN, "nat_type": "none",
             "address": f"/ip4/45.33.32.30/tcp/4001/p2p/{PEER_C}"}]
        self.assertIn(5, self.credited(bundle))
        invented = copy.deepcopy(bundle)
        invented["deliveries"][0]["received_by_peer_ids"] = [
            PEER_B, "12D3KooWInventedPeer"]
        self.assertNotIn(5, self.credited(invented))

    def _soak_bundle(self, **soak_overrides):
        soak = {"peers": 4, "messages": 1000, "duration_seconds": 900,
                "loss_count": 2,
                "latency_ms": {"count": 998, "p50": 10, "p95": 40,
                               "p99": 90},
                "thresholds": {"minimum_peers": 2,
                               "minimum_messages": 100,
                               "minimum_duration_seconds": 900,
                               "maximum_loss_rate": 0.01,
                               "maximum_p95_latency_ms": 100},
                "thresholds_met": True}
        soak.update(soak_overrides)
        return public_bundle(
            soak=soak,
            measurement_class="operator_attested_real_multi_host",
            ended_at_utc="2026-12-22T00:20:00Z")

    def test_soak_row6_checked_arithmetically_not_by_attestation(self):
        self.assertIn(6, self.credited(self._soak_bundle()))
        for bad in ({"peers": 1}, {"messages": 0}, {"duration_seconds": 0},
                    {"loss_count": 1001}, {"loss_count": 500},
                    {"latency_ms": {"p50": 50, "p95": 40, "p99": 90}},
                    {"thresholds": {"minimum_messages": 2000}},
                    {"thresholds": {"vibes": "good"}},
                    {"duration_seconds": 99999}):
            self.assertNotIn(6, self.credited(self._soak_bundle(**bad)),
                             bad)

    def test_outage_row7_counts_must_be_consistent(self):
        outage = {"traffic_during_outage": True,
                  "delivered_during_outage": 90, "lost_during_outage": 10,
                  "messages_during_outage": 100, "recovery_seconds": 12,
                  "replay_rejected_after_restart": True}
        bundle = public_bundle(outage=outage,
                               ended_at_utc="2026-12-22T00:20:00Z")
        self.assertIn(7, self.credited(bundle))
        for key, value in (("delivered_during_outage", -1),
                           ("lost_during_outage", 999),
                           ("recovery_seconds", -5),
                           ("delivered_during_outage", 0)):
            bad = copy.deepcopy(bundle)
            bad["outage"][key] = value
            if key == "delivered_during_outage" and value == 0:
                bad["outage"]["lost_during_outage"] = 0
                bad["outage"]["messages_during_outage"] = 0
            self.assertNotIn(7, self.credited(bad), (key, value))

    def test_revocation_row8_requires_distinct_rotated_peer(self):
        revocation = {"revoked_peer_rejected_on_other_host": True,
                      "rotated_key_admitted": True,
                      "old_key_rejected": True,
                      "revoked_peer_id": PEER_B,
                      "rotated_peer_id": PEER_C}
        bundle = public_bundle(revocation=revocation)
        bundle["peer_id"] = PEER_C  # rotated identity present in bundle
        self.assertIn(8, self.credited(bundle))
        bad = copy.deepcopy(bundle)
        bad["revocation"]["rotated_peer_id"] = PEER_B
        self.assertNotIn(8, self.credited(bad))

    def test_invalid_claimed_rows_are_overclaims(self):
        bundle = overlay_bundle()
        bundle["claimed_rows"] = [1, 99, "3", True]
        verdict = evaluate(bundle, allow_synthetic=True)
        self.assertEqual(verdict["overclaimed_rows"], [99, "3", True])

    def test_cli_require_rows_exit_codes(self):
        script = Path(__file__).with_name(
            "check_second_host_matrix_evidence.py")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.json"
            path.write_text(json.dumps(overlay_bundle()), encoding="utf-8")
            ok = subprocess.run(
                [sys.executable, str(script), str(path),
                 "--allow-synthetic", "--require-rows", "1"],
                capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            bad = subprocess.run(
                [sys.executable, str(script), str(path),
                 "--allow-synthetic", "--require-rows", "3,4,5"],
                capture_output=True, text=True)
            self.assertEqual(bad.returncode, 1)
            real = subprocess.run(
                [sys.executable, str(script), str(path),
                 "--require-rows", "1"], capture_output=True, text=True)
            self.assertEqual(real.returncode, 1)  # synthetic, not allowed
            dup = Path(tmp) / "dup.json"
            dup.write_text('{"live_trading_authorized": true,'
                           ' "live_trading_authorized": false}',
                           encoding="utf-8")
            rejected = subprocess.run(
                [sys.executable, str(script), str(dup)],
                capture_output=True, text=True)
            self.assertEqual(rejected.returncode, 2)


if __name__ == "__main__":
    unittest.main()
