#!/usr/bin/env python3
"""Offline tests for scripts/network_bootstrap.py (fake node binary)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import network_bootstrap as nb  # noqa: E402

PEER = "12D3KooW" + "A" * 40
PEER2 = "12D3KooW" + "B" * 40

FAKE_NODE = """#!/usr/bin/env python3
import os, sys, time
port = os.environ.get("OSIRIS_LISTEN_ADDR", "").rsplit("/", 1)[-1]
print(f"peer_id=12D3KooW{'F' * 36}{port}", flush=True)
print(f"listener_ready address=/ip4/127.0.0.1/tcp/{port}", flush=True)
boot = os.environ.get("OSIRIS_BOOTSTRAP_PEERS", "")
if boot:
    print("peer_connected=" + boot.rsplit("/p2p/", 1)[-1], flush=True)
try:
    while True:
        time.sleep(0.2)
except KeyboardInterrupt:
    pass
"""


class BootstrapParsingTests(unittest.TestCase):
    def test_valid_public_and_loopback(self):
        pub = nb.parse_bootstrap_entry(f"/ip4/8.8.8.8/tcp/4001/p2p/{PEER}")
        self.assertTrue(pub["valid"])
        self.assertEqual(pub["host_class"], "public")
        loop = nb.parse_bootstrap_entry(f"/ip4/127.0.0.1/tcp/4001/p2p/{PEER}")
        self.assertEqual(loop["host_class"], "loopback")
        cgnat = nb.parse_bootstrap_entry(f"/ip4/100.100.1.2/tcp/4001/p2p/{PEER}")
        self.assertEqual(cgnat["host_class"], "overlay_cgnat")

    def test_placeholder_and_malformed_refused(self):
        for bad in (f"/ip4/203.0.113.10/tcp/4001/p2p/{PEER}",
                    "/ip4/8.8.8.8/tcp/4001",
                    "/ip4/8.8.8.8/tcp/4001/p2p/not-a-peer",
                    "REPLACE_WITH_BOOTSTRAP_MULTIADDR"):
            record = nb.parse_bootstrap_entry(bad)
            self.assertFalse(record["valid"], bad)

    def test_resolve_merges_sources_and_dedupes(self):
        with tempfile.TemporaryDirectory() as tmp:
            seed = Path(tmp) / "bootstrap-peers.txt"
            seed.write_text(
                f"# comment\n/ip4/8.8.4.4/tcp/4001/p2p/{PEER2}\n"
                f"/ip4/203.0.113.9/tcp/4001/p2p/{PEER}\n", encoding="utf-8")
            result = nb.resolve_bootstrap(
                [f"/ip4/127.0.0.1/tcp/4001/p2p/{PEER}",
                 f"/ip4/127.0.0.1/tcp/4001/p2p/{PEER}"],
                env={}, seed_file=seed)
            self.assertEqual(result["bootstrap_peers_configured"], 2)
            self.assertTrue(result["public_bootstrap_available"])
            self.assertEqual(len(result["rejected"]), 1)
            self.assertEqual(result["rejected"][0]["reason"],
                             "placeholder_entry_refused")

    def test_no_bootstrap_is_honest_join_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = nb.resolve_bootstrap(
                [], env={}, seed_file=Path(tmp) / "missing.txt")
            self.assertEqual(result["bootstrap_peers_configured"], 0)
            self.assertFalse(result["public_bootstrap_available"])
            self.assertIn("no_bootstrap_configured", result["join_mode"])


class NodeEnvTests(unittest.TestCase):
    def test_env_is_paper_only_and_durable(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            env = nb.node_env(state, listen_port=4001, health_port=19090,
                              bootstrap=[f"/ip4/127.0.0.1/tcp/4001/p2p/{PEER}"],
                              mdns=True, base_env={})
            self.assertEqual(env["OSIRIS_PAPER_KILL_SWITCH"], "engaged")
            self.assertEqual(env["OSIRIS_MDNS_ENABLED"], "1")
            self.assertTrue(env["OSIRIS_PEER_CACHE"].endswith("peer-cache.json"))
            self.assertIn(PEER, env["OSIRIS_BOOTSTRAP_PEERS"])


class FakeBinaryRunTests(unittest.TestCase):
    def _fake_binary(self, tmp: str) -> Path:
        binary = Path(tmp) / "fake-node"
        binary.write_text(FAKE_NODE, encoding="utf-8")
        binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
        return binary

    def _run(self, argv: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(Path(__file__).parent / "network_bootstrap.py"),
             *argv], capture_output=True, text=True, timeout=120)

    def test_local_mesh_sustained_same_host_labelled(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = self._fake_binary(tmp)
            result = self._run(["local-mesh", "--nodes", "3", "--seconds", "2",
                                "--base-port", "25101",
                                "--state-dir", tmp, "--binary", str(binary)])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertTrue(payload["passed"])
            self.assertEqual(payload["joined_nodes"], 2)
            self.assertEqual(payload["scope"], "same_host_local_only")
            self.assertFalse(payload["independent_hosts_verified"])
            self.assertFalse(payload["public_nat_verified"])
            self.assertFalse(payload["acceptance"])
            self.assertFalse(payload["live_trading_authorized"])

    def test_start_writes_live_status_and_arms_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = self._fake_binary(tmp)
            result = self._run(["start", "--seconds", "2",
                                "--listen-port", "25201", "--health-port", "25202",
                                "--state-dir", tmp, "--binary", str(binary),
                                "--bootstrap",
                                f"/ip4/127.0.0.1/tcp/4001/p2p/{PEER}"])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            status = json.loads((Path(tmp) / "network-status.json").read_text())
            self.assertTrue(status["peer_id"].startswith("12D3KooW"))
            self.assertEqual(status["connected_peers"], [PEER])
            self.assertEqual(status["auto_evidence_hook"]["state"],
                             "armed_waiting_for_first_real_join")
            self.assertFalse(status["keyless"]["enabled"])
            self.assertFalse(status["licensed"])
            self.assertFalse(status["relay_to_peers_authorized"])

    def test_missing_binary_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run(["start", "--seconds", "1", "--state-dir", tmp,
                                "--binary", str(Path(tmp) / "nope")])
            # Falls back to a built binary if the checkout has one; either
            # way it must not claim a running node it did not start.
            if nb.find_binary() is None:
                self.assertEqual(result.returncode, 2)
                self.assertIn("binary_missing_fail_closed", result.stdout)

    def test_plan_reports_honest_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run(["plan", "--state-dir", tmp, "--keyless"])
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["keyless"]["broadcast_scope"],
                             "own_node_only")
            self.assertFalse(payload["live_trading_authorized"])
            self.assertFalse(payload["acceptance"])


if __name__ == "__main__":
    unittest.main()
