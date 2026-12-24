#!/usr/bin/env python3
"""Offline tests: second-host evidence validator + shell classifier (#405)."""
import copy, json, subprocess, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from check_second_host_evidence import classify_peer, validate_bundle, validate_set

ROOT = Path(__file__).resolve().parents[1]
def bundle(**kw):
    b = {"schema": "osiris.second-host-evidence.v1", "captured_at_utc": "20261222T000000Z",
         "classification": "overlay-candidate", "result": "peer-connected",
         "live_trading_authorized": False, "paper_only": True,
         "host": {"hostname": "host-a", "uname": "Linux", "tailscale_ipv4": "100.64.0.2"},
         "git_head": "bdc231ce0d8aef142837d815239d7d992aa584ba", "binary_sha256": "d282b599a0ad771da1d235db17c417fa4f85a839264e22883615e32d4799fad3", "peer_id": "12D3KooWA",
         "listener_address": "/ip4/0.0.0.0/tcp/4001",
         "bootstrap_peer": "/ip4/100.64.0.3/tcp/4001/p2p/12D3KooWB",
         "peer_connected_count": 1, "connection_relayed": "false", "health_ok": 1, "dr": None}
    b.update(kw); return b

class ClassifyTests(unittest.TestCase):
    def test_classes(self):
        cases = {"": "single-node", "/ip4/127.0.0.1/tcp/1/p2p/X": "loopback",
                 "/ip4/100.64.0.1/tcp/1/p2p/X": "overlay-candidate",
                 "/ip4/100.127.255.1/tcp/1/p2p/X": "overlay-candidate",
                 "/ip4/100.128.0.1/tcp/1/p2p/X": "cross-host-candidate",
                 "/ip4/100.1.2.3/tcp/1/p2p/X": "cross-host-candidate",
                 "/ip4/192.168.1.1/tcp/1/p2p/X": "private-lan",
                 "/ip4/172.31.0.1/tcp/1/p2p/X": "private-lan",
                 "/ip4/172.32.0.1/tcp/1/p2p/X": "cross-host-candidate",
                 "/ip4/169.254.1.1/tcp/1/p2p/X": "link-local",
                 "/ip4/192.0.2.1/tcp/1/p2p/X": "private-lan",
                 "/dns4/example.com/tcp/1/p2p/X": "dns-unresolved",
                 "/ip6/::1/tcp/1/p2p/X": "loopback",
                 "/ip4/999.1.1.1/tcp/1/p2p/X": "dns-unresolved"}
        for peer, want in cases.items():
            self.assertEqual(classify_peer(peer), want, peer)
    def test_shell_classifier_agrees(self):
        for peer in ["/ip4/100.64.0.1/tcp/1/p2p/X", "/ip4/100.128.0.1/tcp/1/p2p/X",
                     "/ip4/192.168.1.1/tcp/1/p2p/X", "/ip4/8.8.8.8/tcp/1/p2p/X",
                     "/ip4/203.0.113.9/tcp/1/p2p/X", "/dns4/x.example/tcp/1/p2p/X", ""]:
            out = subprocess.run(["sh", str(ROOT / "scripts/second_host_evidence.sh"),
                                  "--classify", peer], capture_output=True, text=True)
            self.assertEqual(out.stdout.strip(), classify_peer(peer), peer)

class BundleTests(unittest.TestCase):
    def test_overlay_pair_consistent_but_never_acceptance(self):
        a = bundle()
        b = bundle(peer_id="12D3KooWB", host={"hostname": "host-b"},
                   bootstrap_peer="/ip4/100.64.0.2/tcp/4001/p2p/12D3KooWA")
        v = validate_set([a, b])
        self.assertTrue(v["consistent"], v)
        self.assertEqual(v["candidate_rows"], ["overlay_reachability_only_not_a_matrix_row"])
        self.assertEqual(v["matrix_rows_satisfied"], [])
        self.assertFalse(v["acceptance"]); self.assertFalse(v["close_ready_366_405"])
    def test_overclaims_rejected(self):
        for peer, claimed in [("/ip4/192.168.1.9/tcp/1/p2p/12D3KooWB", "cross-host-candidate"),
                              ("/ip4/100.64.0.3/tcp/1/p2p/12D3KooWB", "cross-host-candidate"),
                              ("/ip4/127.0.0.1/tcp/1/p2p/12D3KooWB", "overlay-candidate"),
                              ("/ip4/8.8.8.8/tcp/1/p2p/12D3KooWB", "tailscale-overlay-candidate")]:
            errs, _ = validate_bundle(bundle(bootstrap_peer=peer, classification=claimed))
            self.assertTrue(any("overclaim" in e or "tailscale_label" in e for e in errs), (peer, errs))
    def test_fail_closed_fields(self):
        for kw in [{"live_trading_authorized": True}, {"paper_only": False},
                   {"git_head": "not-a-git-checkout"}, {"binary_sha256": "unavailable"},
                   {"peer_connected_count": 0}, {"result": "peer-not-connected"},
                   {"health_ok": 0}, {"captured_at_utc": "20261301T000000Z"},
                   {"bootstrap_peer": "/ip4/100.64.0.3/tcp/1/p2p/12D3KooWA"}]:
            errs, _ = validate_bundle(bundle(**kw))
            self.assertTrue(errs, kw)
    def test_pair_cross_checks(self):
        a = bundle()
        same_host = bundle(peer_id="12D3KooWB")  # same hostname host-a
        self.assertIn("duplicate_hostname_not_independent", validate_set([a, same_host])["errors"])
        diff_head = bundle(peer_id="12D3KooWB", host={"hostname": "host-b"}, git_head="eff6c462f9c23fec7eb362d1ce36ff1553121522")
        self.assertIn("git_head_mismatch_across_hosts", validate_set([a, diff_head])["errors"])
        stranger = bundle(peer_id="12D3KooWZ", host={"hostname": "host-b"},
                          bootstrap_peer="/ip4/100.64.0.9/tcp/1/p2p/12D3KooWY")
        self.assertIn("no_cross_referenced_peer_id", validate_set([a, stranger])["errors"])
    def test_filler_future_and_bool_health_rejected(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 24, tzinfo=timezone.utc)
        for kw, needle in (({"git_head": "a" * 40}, "git_head"),
                           ({"binary_sha256": "ab" * 32}, "binary_sha256"),
                           ({"captured_at_utc": "20990101T000000Z"}, "future"),
                           ({"health_ok": True}, "health"),
                           ({"health_ok": 1.0}, "health"),
                           ({"peer_id": "x"}, "peer_id"),
                           ({"host": {"hostname": "example"}}, "hostname")):
            errs, _ = validate_bundle(bundle(**kw), now=now)
            self.assertTrue(any(needle in e for e in errs), (kw, errs))

    def test_duplicate_json_keys_rejected_by_cli(self):
        import tempfile
        raw = json.dumps(bundle()).replace(
            '"live_trading_authorized": false',
            '"live_trading_authorized": true, "live_trading_authorized": false')
        with tempfile.NamedTemporaryFile("w", suffix=".json") as fh:
            fh.write(raw); fh.flush()
            out = subprocess.run(
                [sys.executable, str(ROOT / "scripts/check_second_host_evidence.py"),
                 fh.name], capture_output=True, text=True)
        self.assertEqual(out.returncode, 2)
        self.assertFalse(json.loads(out.stdout)["consistent"])

    def test_public_pair_only_row1_candidate(self):
        a = bundle(classification="cross-host-candidate",
                   bootstrap_peer="/ip4/8.8.8.8/tcp/4001/p2p/12D3KooWB")
        b = bundle(peer_id="12D3KooWB", host={"hostname": "host-b"},
                   classification="cross-host-candidate",
                   bootstrap_peer="/ip4/8.8.4.4/tcp/4001/p2p/12D3KooWA")
        v = validate_set([a, b])
        self.assertTrue(v["consistent"], v)
        self.assertEqual(v["candidate_rows"], ["row1_direct_candidate_only"])
        self.assertFalse(v["acceptance"])

if __name__ == "__main__":
    unittest.main()
