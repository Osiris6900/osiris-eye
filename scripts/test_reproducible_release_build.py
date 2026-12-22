#!/usr/bin/env python3
"""Offline tests for the reproducible paper-only release bundle."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reproducible_release_build import (  # noqa: E402
    build, deterministic_tar_gz, normalized_env, verify)
from test_generate_release_sbom import make_root  # noqa: E402


class DeterminismTests(unittest.TestCase):
    def test_tar_gz_byte_deterministic_and_order_independent(self):
        files = [("b.txt", b"two", False), ("a.sh", b"#!/bin/sh\n", True)]
        self.assertEqual(deterministic_tar_gz(files, 1700000000),
                         deterministic_tar_gz(list(reversed(files)), 1700000000))
        self.assertNotEqual(deterministic_tar_gz(files, 1700000000),
                            deterministic_tar_gz(files, 1700000001))

    def test_normalized_env(self):
        env = normalized_env(Path("/build/root"), 42, base={"PATH": "/usr/bin"})
        self.assertEqual(env["SOURCE_DATE_EPOCH"], "42")
        self.assertEqual(env["TZ"], "UTC")
        self.assertEqual(env["CARGO_INCREMENTAL"], "0")
        self.assertIn("--remap-path-prefix=/build/root=/osiris-eye", env["RUSTFLAGS"])


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = make_root(base / "repo")
        (self.root / "README.md").write_text("paper only\n")
        for cmd in (["git", "init", "-q"], ["git", "add", "-A"],
                    ["git", "-c", "user.email=t@t", "-c", "user.name=t",
                     "commit", "-qm", "fixture"]):
            subprocess.run(cmd, cwd=self.root, check=True, capture_output=True)
        self.out = base / "bundle"

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self, **kw):
        return build(self.root, self.out, epoch=1700000000, compiled="none",
                     allow_dirty=False, allow_missing=False, **kw)

    def test_build_and_verify_round_trip(self):
        manifest = self._build()
        self.assertIs(manifest["paper_only"], True)
        self.assertIs(manifest["live_trading_authorized"], False)
        self.assertIs(manifest["signed"], False)
        self.assertGreater(manifest["sbom_components"], 0)
        self.assertEqual(verify(self.out), [])
        # Rebuild elsewhere: identical artifact hashes for identical inputs.
        out2 = Path(self.tmp.name) / "bundle2"
        manifest2 = build(self.root, out2, epoch=1700000000, compiled="none",
                          allow_dirty=False, allow_missing=False)
        self.assertEqual([a["sha256"] for a in manifest["artifacts"]],
                         [a["sha256"] for a in manifest2["artifacts"]])

    def test_verify_detects_tamper_and_extra_file(self):
        self._build()
        sbom = self.out / "release-sbom.cdx.json"
        sbom.write_text(sbom.read_text() + " ")
        self.assertTrue(any("mismatch" in p for p in verify(self.out)))
        (self.out / "sneaky.bin").write_bytes(b"x")
        self.assertTrue(any("unlisted" in p for p in verify(self.out)))

    def test_dirty_tree_and_nonempty_out_fail_closed(self):
        (self.root / "README.md").write_text("changed\n")
        with self.assertRaisesRegex(ValueError, "dirty"):
            self._build()
        manifest = build(self.root, self.out, epoch=1700000000, compiled="none",
                         allow_dirty=True, allow_missing=False)
        self.assertTrue(any("DIRTY" in n for n in manifest["completeness"]))
        with self.assertRaisesRegex(ValueError, "not empty"):
            self._build()

    def test_missing_toolchain_fails_closed_unless_allowed(self):
        # PATH with git/python3 but no cargo/npm: compiled=all must refuse,
        # then record a partial bundle when explicitly allowed.
        import os
        import shutil
        from unittest.mock import patch
        fake_bin = Path(self.tmp.name) / "bin"
        fake_bin.mkdir()
        for tool in ("git", "python3"):
            (fake_bin / tool).symlink_to(shutil.which(tool))
        with patch.dict(os.environ, {"PATH": str(fake_bin)}):
            with self.assertRaisesRegex(ValueError, "cargo not found"):
                build(self.root, self.out, epoch=1700000000, compiled="all",
                      allow_dirty=False, allow_missing=False)
        out2 = Path(self.tmp.name) / "partial"
        with patch.dict(os.environ, {"PATH": str(fake_bin)}):
            manifest = build(self.root, out2, epoch=1700000000, compiled="all",
                             allow_dirty=False, allow_missing=True)
        self.assertTrue(any("missing" in n for n in manifest["completeness"]))
        self.assertEqual(verify(out2), [])


if __name__ == "__main__":
    unittest.main()
