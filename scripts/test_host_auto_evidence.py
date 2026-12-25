#!/usr/bin/env python3
"""Offline SYNTHETIC tests for the host auto-evidence collector.

Every fixture here is synthetic and labelled as such; nothing in this file
is real second-host evidence and no test may claim acceptance.
"""
import hashlib
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import host_auto_evidence as hae  # noqa: E402
from check_second_host_evidence import validate_set  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
HEAD = "bdc231ce0d8aef142837d815239d7d992aa584ba"
BOOT = "/ip4/100.64.0.3/tcp/4001/p2p/12D3KooWB"  # CGNAT overlay, synthetic


def write_log(path: Path, *extra: str) -> None:
    path.write_text("\n".join([
        "peer_id=12D3KooWA",
        "listener_ready listener=ListenerId(1) address=/ip4/0.0.0.0/tcp/4001",
        *extra,
    ]) + "\n", encoding="utf-8")


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "node.log"
        self.binary = self.root / "osiris-p2p-node"
        self.binary.write_bytes(b"synthetic-binary")
        self.kwargs = dict(
            log_path=self.log, bootstrap_peer=BOOT,
            state_dir=self.root / "state", out_dir=self.root / "out",
            binary=str(self.binary), git_head=HEAD, health_ok=1,
            synthetic=True, hostname="synthetic-host-a")

    def tearDown(self):
        self.tmp.cleanup()

    def test_first_run_registration_is_idempotent(self):
        reg1, created1 = hae.self_register(self.root / "s", synthetic=True,
                                           hostname="synthetic-host-a")
        reg2, created2 = hae.self_register(self.root / "s", synthetic=True,
                                           hostname="synthetic-host-a")
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(reg1, reg2)
        self.assertTrue(reg1["synthetic"])
        self.assertFalse(reg1["acceptance"])
        self.assertFalse(reg1["live_trading_authorized"])

    def test_synthetic_overlay_join_collects_but_never_acceptance(self):
        write_log(self.log, "peer_connected=12D3KooWB",
                  "node.key PRIVATE KEY must-never-be-copied")
        result = hae.collect(**self.kwargs)
        self.assertEqual(result["status"], "collected", result)
        self.assertTrue(result["consistent"], result)
        self.assertEqual(result["classification"], "overlay-candidate")
        self.assertFalse(result["acceptance"])
        bundle_dir = Path(result["bundle_dir"])
        bundle = json.loads((bundle_dir / "evidence.json").read_text())
        self.assertTrue(bundle["synthetic"])
        self.assertFalse(bundle["acceptance"])
        self.assertFalse(bundle["live_trading_authorized"])
        self.assertEqual(bundle["joined_peer_ids"], ["12D3KooWB"])
        self.assertNotIn("PRIVATE KEY", json.dumps(bundle))
        self.assertNotIn("must-never-be-copied", json.dumps(bundle))
        # Existing checker agrees it is consistent, still not acceptance.
        verdict = validate_set([bundle])
        self.assertTrue(verdict["consistent"], verdict)
        self.assertFalse(verdict["acceptance"])
        self.assertEqual(verdict["matrix_rows_satisfied"], [])
        combined = json.loads((bundle_dir / "verdict.json").read_text())
        self.assertFalse(combined["acceptance"])
        self.assertTrue(combined["synthetic"])
        # Synthetic credits no matrix row as real evidence.
        self.assertEqual(combined["matrix_verdict"]["credited_rows"], [])
        draft = (bundle_dir / "issue-comment-draft.md").read_text()
        self.assertIn("SYNTHETIC", draft)
        self.assertIn("acceptance: false", draft)
        self.assertIn("NOT posted automatically", draft)
        manifest = json.loads((bundle_dir / "manifest.json").read_text())
        for name, digest in manifest["files"].items():
            self.assertEqual(
                digest, hashlib.sha256((bundle_dir / name).read_bytes()).hexdigest())

    def test_no_join_and_self_join_collect_nothing(self):
        write_log(self.log)
        self.assertEqual(hae.collect(**self.kwargs)["status"], "no_join_observed")
        write_log(self.log, "peer_connected=12D3KooWA")  # self-connection only
        self.assertEqual(hae.collect(**self.kwargs)["status"], "no_join_observed")
        self.assertFalse((self.root / "out").exists())

    def test_unrelated_join_is_not_the_second_host(self):
        write_log(self.log, "peer_connected=12D3KooWZ")
        result = hae.collect(**self.kwargs)
        self.assertEqual(result["status"], "no_join_observed")
        self.assertEqual(result["reason"], "bootstrap_peer_not_among_joined_peers")

    def test_missing_peer_id_fails_closed(self):
        self.log.write_text("peer_connected=12D3KooWB\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            hae.collect(**self.kwargs)

    def test_loopback_join_stays_loopback(self):
        write_log(self.log, "peer_connected=12D3KooWB")
        result = hae.collect(**{**self.kwargs,
                                "bootstrap_peer": "/ip4/127.0.0.1/tcp/4001/p2p/12D3KooWB"})
        self.assertEqual(result["classification"], "loopback")
        self.assertFalse(result["acceptance"])

    def test_first_join_dedupe_and_force(self):
        write_log(self.log, "peer_connected=12D3KooWB")
        first = hae.collect(**self.kwargs)
        second = hae.collect(**self.kwargs)
        self.assertEqual(second["status"], "already_collected")
        self.assertEqual(second["bundle_dir"], first["bundle_dir"])
        forced = hae.collect(**{**self.kwargs, "force": True})
        self.assertEqual(forced["status"], "collected")

    def test_watch_triggers_when_peer_joins(self):
        write_log(self.log)

        def join_later():
            time.sleep(0.3)
            with self.log.open("a", encoding="utf-8") as fh:
                fh.write("peer_connected=12D3KooWB\n")

        threading.Thread(target=join_later, daemon=True).start()
        result = hae.watch(timeout=10, interval=0.1, **self.kwargs)
        self.assertEqual(result["status"], "collected", result)
        self.assertFalse(result["acceptance"])

    def test_watch_timeout_is_honest_no_join(self):
        write_log(self.log)
        result = hae.watch(timeout=0.4, interval=0.1, **self.kwargs)
        self.assertEqual(result["status"], "no_join_observed")

    def test_cli_collect_synthetic_exit_codes(self):
        write_log(self.log, "peer_connected=12D3KooWB")
        cmd = [sys.executable, str(ROOT / "scripts/host_auto_evidence.py"),
               "collect", "--log", str(self.log), "--bootstrap-peer", BOOT,
               "--state-dir", str(self.root / "cli-state"),
               "--out-dir", str(self.root / "cli-out"),
               "--binary", str(self.binary), "--git-head", HEAD,
               "--health-ok", "--health-url", "", "--synthetic"]
        out = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(json.loads(out.stdout)["status"], "collected")
        write_log(self.log)  # no join now
        cmd[cmd.index("--state-dir") + 1] = str(self.root / "cli-state-2")
        out = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(out.returncode, 3, out.stdout + out.stderr)

    def test_reconnect_churn_does_not_inflate_peer_count(self):
        write_log(self.log,
                  "peer_connected=12D3KooWB",
                  "peer_disconnected=12D3KooWB cause=Closed remaining=0",
                  "peer_connected=12D3KooWB",
                  "peer_disconnected=12D3KooWB cause=Closed remaining=0")
        result = hae.collect(**self.kwargs)
        self.assertEqual(result["status"], "collected")
        bundle = json.loads((Path(result["bundle_dir"]) / "evidence.json")
                            .read_text())
        self.assertEqual(bundle["peer_connected_count"], 1)
        self.assertEqual(bundle["joined_peer_ids"], ["12D3KooWB"])
        # The join happened, but the peer is not currently connected.
        self.assertEqual(
            bundle["collector"]["currently_connected_peer_ids"], [])
        self.assertFalse(bundle["acceptance"])


    def test_hook_rejects_missing_or_malformed_peer_immediately(self):
        # Regression: the shell hook used to forward an empty peer to
        # ``watch``, which then waited out the full timeout (and could
        # attribute any unrelated join to the second host) instead of
        # failing closed with a usage error.
        hook = str(ROOT / "scripts/host_auto_evidence_hook.sh")
        bad_argv = [
            [], [""], ["   "],
            ["/ip4/100.64.0.3/tcp/4001"],                # no /p2p/<PeerId>
            ["/ip4/100.64.0.3/tcp/4001/p2p/"],           # empty peer id
            ["/ip4/100.64.0.3/tcp/4001/p2p/abc/extra"],  # trailing segment
            [BOOT, "node.log", "extra-arg"],
        ]
        for argv in bad_argv:
            with self.subTest(argv=argv):
                out = subprocess.run(["sh", hook, *argv], capture_output=True,
                                     text=True, timeout=10)
                self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
                self.assertIn("usage:", out.stderr)


if __name__ == "__main__":
    unittest.main()
