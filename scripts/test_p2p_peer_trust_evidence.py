"""Offline checks for process-local peer-trust evidence and the multi-host blocker."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from p2p_peer_trust_evidence import main as evidence_main
from p2p_peer_trust_evidence import validate
from p2p_peer_trust_multihost_harness import main as harness_main


BLOCKER = "multi-host admission, revocation, and key-rotation measurement"


def evidence(**overrides):
    payload = {
        "schema": "osiris.peer_trust_evidence.v1",
        "scope": "process-local",
        "multi_host_measured": False,
        "live_trading_authorized": False,
        "automatic_routing_enabled": False,
        "tests": ["process_local_rotation_rollback_and_revocation_gate_admission"],
        "blocked": [{
            "item": BLOCKER,
            "status": "BLOCKED",
            "owner": "external/human",
            "unblock": ["hosts", "commit and binary hashes", "revocation and rotation logs", "independent review"],
        }],
    }
    payload.update(overrides)
    return payload


class EvidenceTests(unittest.TestCase):
    def test_process_local_file_is_accepted(self):
        self.assertEqual(validate(evidence()), [])

    def test_multi_host_or_live_trading_claim_is_rejected(self):
        self.assertIn("multi_host_measured", validate(evidence(multi_host_measured=True)))
        self.assertIn("live_trading_authorized", validate(evidence(live_trading_authorized=True)))
        self.assertIn("scope", validate(evidence(scope="independent-hosts")))

    def test_cli_rejects_duplicate_key_laundering_and_oversize(self):
        # A first live_trading_authorized=true must not be laundered away
        # by a second false key (json.loads keeps only the last value).
        raw = json.dumps(evidence()).replace(
            '"live_trading_authorized": false',
            '"live_trading_authorized": true, "live_trading_authorized": false')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            path.write_text(raw, encoding="utf-8")
            self.assertEqual(evidence_main([str(path)]), 1)
            path.write_text(json.dumps(evidence(tests=["x" * (2 * 1024 * 1024)])),
                            encoding="utf-8")
            self.assertEqual(evidence_main([str(path)]), 1)
            path.write_text("[" * 10000 + "]" * 10000, encoding="utf-8")
            self.assertEqual(evidence_main([str(path)]), 1)

    def test_missing_blocker_is_rejected(self):
        self.assertIn("multi_host_blocker_missing", validate(evidence(blocked=[{"item": "other", "status": "BLOCKED", "owner": "external/human", "unblock": ["a", "b", "c", "d"]}])))


class HarnessTests(unittest.TestCase):
    def test_missing_bundle_is_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "blocker.json"
            status = harness_main(["--output", str(output)])
            self.assertEqual(status, 2)
            document = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(document["status"], "BLOCKED")
            self.assertFalse(document["multi_host_measured"])
            self.assertFalse(document["harness_verified_multi_host"])
            self.assertFalse(document["measurement_executed_by_harness"])
            self.assertFalse(document["accepted"])
            self.assertFalse(document["live_trading_authorized"])
            self.assertGreaterEqual(len(document["unblock"]), 4)

    def test_simulated_or_shared_boot_id_stays_blocked(self):
        bundle = {
            "schema": "osiris.peer_trust_multihost_bundle.v1",
            "simulated": True,
            "live_trading_authorized": False,
            "commit": "a" * 40,
            "hosts": [
                {"boot_id": "same", "binary_sha256": "ab" * 32, "peer_id": "peer-a"},
                {"boot_id": "same", "binary_sha256": "ab" * 32, "peer_id": "peer-b"},
            ],
            "checks": {
                "admission": True,
                "revocation_disconnect": True,
                "key_rotation_accepted": True,
                "key_rollback_rejected": True,
            },
            "operator_attestation": {"name": "operator", "statement": "I ran this on two machines."},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            path.write_text(json.dumps(bundle), encoding="utf-8")
            output = Path(directory) / "out.json"
            status = harness_main(["--bundle", str(path), "--output", str(output)])
            self.assertEqual(status, 2)
            document = json.loads(output.read_text(encoding="utf-8"))
            self.assertIn("simulated", document["missing"])
            self.assertIn("distinct_boot_ids", document["missing"])
            self.assertFalse(document["multi_host_measured"])

    def test_duplicate_key_bundle_stays_blocked(self):
        # simulated=true laundered by a second false key must stay BLOCKED.
        bundle = {
            "schema": "osiris.peer_trust_multihost_bundle.v1",
            "simulated": False,
            "live_trading_authorized": False,
            "commit": "b" * 40,
            "hosts": [
                {"boot_id": "boot-a", "binary_sha256": "aa" * 32, "peer_id": "peer-a"},
                {"boot_id": "boot-b", "binary_sha256": "bb" * 32, "peer_id": "peer-b"},
            ],
            "checks": {
                "admission": True,
                "revocation_disconnect": True,
                "key_rotation_accepted": True,
                "key_rollback_rejected": True,
            },
            "operator_attestation": {"name": "Ada Operator", "statement": "Ran the two-host procedure and retained the logs."},
        }
        raw = json.dumps(bundle).replace(
            '"simulated": false', '"simulated": true, "simulated": false')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            path.write_text(raw, encoding="utf-8")
            output = Path(directory) / "out.json"
            status = harness_main(["--bundle", str(path), "--output", str(output)])
            self.assertEqual(status, 2)
            document = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(document["status"], "BLOCKED")
            self.assertFalse(document["accepted"])

    def test_complete_shape_is_not_acceptance(self):
        bundle = {
            "schema": "osiris.peer_trust_multihost_bundle.v1",
            "simulated": False,
            "live_trading_authorized": False,
            "commit": "b" * 40,
            "hosts": [
                {"boot_id": "boot-a", "binary_sha256": "aa" * 32, "peer_id": "peer-a"},
                {"boot_id": "boot-b", "binary_sha256": "bb" * 32, "peer_id": "peer-b"},
            ],
            "checks": {
                "admission": True,
                "revocation_disconnect": True,
                "key_rotation_accepted": True,
                "key_rollback_rejected": True,
            },
            "operator_attestation": {"name": "Ada Operator", "statement": "Ran the two-host procedure and retained the logs."},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            path.write_text(json.dumps(bundle), encoding="utf-8")
            output = Path(directory) / "out.json"
            status = harness_main(["--bundle", str(path), "--output", str(output)])
            self.assertEqual(status, 0)
            document = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(document["status"], "operator_bundle_shape_ok_not_accepted")
            self.assertFalse(document["accepted"])
            self.assertFalse(document["harness_verified_multi_host"])
            self.assertFalse(document["release_gate_updated"])
            self.assertFalse(document["multi_host_measured"])


if __name__ == "__main__":
    unittest.main()
