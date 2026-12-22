#!/usr/bin/env python3
"""The T01 residual check records paste and refuses to accept the gate."""

import json
import shutil
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_t01_residual as residual

ROOT = Path(__file__).resolve().parents[1]


def gate(status="Partial", accepted=False):
    return {
        "live_trading_authorized": False,
        "items": [{"id": "T01", "status": status, "acceptance_satisfied": accepted}],
    }


def report(version="1.0.15"):
    return {
        "findings": [{
            "name": "paste",
            "version": version,
            "classification": "maintenance-only",
            "ids": ["RUSTSEC-2024-0436"],
        }]
    }


class T01ResidualTest(unittest.TestCase):
    def test_current_tree_has_no_paste_and_t01_still_unaccepted(self):
        completed = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "check_t01_residual.py")],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["paste_versions"], [])
        self.assertIsNone(result["advisory_id"])
        self.assertFalse(result["blocks_t01_implemented"])
        self.assertFalse(result["t01_accepted"])
        self.assertFalse(result["live_trading_authorized"])
        self.assertNotEqual(result["t01_status"], "Implemented with evidence")

    def test_report_must_match_the_locked_paste_version(self):
        with self.assertRaises(ValueError):
            residual.evaluate({"1.0.15"}, set(), gate())
        with self.assertRaises(ValueError):
            residual.evaluate(set(), {"1.0.15"}, gate())
        with self.assertRaises(ValueError):
            residual.evaluate({"1.0.16"}, {"1.0.15"}, gate())

    def test_implemented_t01_is_rejected_while_paste_remains(self):
        with self.assertRaises(ValueError):
            residual.evaluate({"1.0.15"}, {"1.0.15"}, gate("Implemented with evidence", True))

    def test_removing_paste_still_does_not_accept_t01(self):
        result = residual.evaluate(set(), set(), gate("Implemented with evidence", True))
        self.assertFalse(result["t01_accepted"])
        self.assertFalse(result["blocks_t01_implemented"])
        self.assertIsNone(result["advisory_id"])

    def test_vulnerability_reclassification_fails_closed(self):
        bad = report()
        bad["findings"][0]["classification"] = "vulnerability"
        with self.assertRaises(ValueError):
            residual.paste_in_report(bad)

    def _vendored_tree(self, tmp):
        root = Path(tmp)
        for rel in (
            "services/p2p-node/vendor/netlink-packet-core",
            "docs/CRATE_LICENSE_PROVENANCE.json",
            "services/p2p-node/Cargo.toml",
            "services/p2p-node/Cargo.lock",
            "services/p2p-node/fuzz/Cargo.toml",
            "services/p2p-node/fuzz/Cargo.lock",
        ):
            src, dst = ROOT / rel, root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        return root

    def test_vendored_disposition_verifies_and_never_claims_upstream_match(self):
        result = residual.vendored_evaluate(ROOT)
        self.assertTrue(result["vendored_disposition_verified"])
        self.assertFalse(result["vendored_matches_upstream_proven"])
        self.assertGreaterEqual(result["vendored_files_hashed"], 17)

    def test_vendored_tampering_fails_closed(self):
        vendor_rel = "services/p2p-node/vendor/netlink-packet-core"
        with tempfile.TemporaryDirectory() as tmp:
            root = self._vendored_tree(tmp)
            target = root / vendor_rel / "src" / "lib.rs"
            target.write_text(target.read_text() + "\n// tampered\n")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                residual.vendored_evaluate(root)
        with tempfile.TemporaryDirectory() as tmp:
            root = self._vendored_tree(tmp)
            (root / vendor_rel / "src" / "extra.rs").write_text("pub fn x() {}\n")
            with self.assertRaisesRegex(ValueError, "file set disagrees"):
                residual.vendored_evaluate(root)
        with tempfile.TemporaryDirectory() as tmp:
            root = self._vendored_tree(tmp)
            manifest = root / "services/p2p-node/fuzz/Cargo.toml"
            manifest.write_text(manifest.read_text().replace(
                "vendor/netlink-packet-core", "vendor/elsewhere"))
            with self.assertRaisesRegex(ValueError, "patch.crates-io"):
                residual.vendored_evaluate(root)
    def test_all_cargo_lockfiles_are_checked_for_paste(self):
        locks = [str(path.relative_to(ROOT)) for path in residual.discover_locks(ROOT)]
        self.assertIn("services/p2p-node/fuzz/Cargo.lock", locks)
        self.assertEqual(len(locks), len(set(locks)))
        self.assertTrue(all(lock.endswith("Cargo.lock") for lock in locks))


if __name__ == "__main__":
    unittest.main()
