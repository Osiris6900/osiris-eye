#!/usr/bin/env python3
"""Offline tests for the stdlib-only release SBOM generator."""
import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_release_sbom import EXPECTED_LOCKS, build_release_sbom  # noqa: E402

CHECKSUM = "ab" * 32
CARGO_LOCK = f'''version = 4

[[package]]
name = "osiris-p2p-node"
version = "0.1.0"

[[package]]
name = "serde"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "{CHECKSUM}"
'''
NPM_LOCK = json.dumps({
    "name": "osiris-eye-web", "lockfileVersion": 3,
    "packages": {"": {"name": "osiris-eye-web", "version": "0.1.0"},
                 "node_modules/left-pad": {
                     "version": "1.3.0",
                     "integrity": "sha512-" + base64.b64encode(b"\x01" * 64).decode()}},
})
PY_LOCK = ("# schema: osiris.python-deployment-lock.v1\n"
           f"anyio==4.16.0 \\\n    --hash=sha256:{'cd' * 32}\n")


def make_root(base: Path) -> Path:
    for rel in EXPECTED_LOCKS:
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if rel.endswith("Cargo.lock"):
            path.write_text(CARGO_LOCK)
        elif rel.endswith("package-lock.json"):
            path.write_text(NPM_LOCK)
        else:
            path.write_text(PY_LOCK)
    # Manifest without a lockfile must be reported unresolved, not dropped.
    orphan = base / "apps/orphan-desktop/Cargo.toml"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_text('[package]\nname = "angel"\nversion = "0.1.0"\n')
    return base


class ReleaseSbomTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_root(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_components_dedup_and_labels(self):
        sbom = build_release_sbom(self.root, source_date_epoch=1700000000)
        self.assertEqual(sbom["bomFormat"], "CycloneDX")
        refs = [c["bom-ref"] for c in sbom["components"]]
        self.assertEqual(refs, sorted(set(refs)))  # deduped across 5 Cargo.locks
        self.assertIn("pkg:cargo/serde@1.0.0", refs)
        self.assertIn("pkg:npm/left-pad@1.3.0", refs)
        self.assertIn("pkg:pypi/anyio@4.16.0", refs)
        self.assertIn("local:cargo/osiris-p2p-node@0.1.0", refs)
        serde = next(c for c in sbom["components"] if c["name"] == "serde")
        sources = next(p["value"] for p in serde["properties"]
                       if p["name"] == "osiris:source-lockfiles")
        self.assertEqual(len(sources.split()), 5)
        props = {p["name"]: p["value"] for p in sbom["metadata"]["properties"]}
        self.assertEqual(props["osiris:live_trading_authorized"], "false")
        self.assertIn("licenses not included", props["osiris:completeness"])
        self.assertIn("apps/orphan-desktop/Cargo.toml", props["osiris:unresolved-manifests"])
        self.assertEqual(sbom["metadata"]["timestamp"], "2023-11-14T22:13:20Z")

    def test_deterministic(self):
        a = build_release_sbom(self.root, 1700000000)
        b = build_release_sbom(self.root, 1700000000)
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))

    def test_missing_lock_fails_closed(self):
        (self.root / EXPECTED_LOCKS[0]).unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            build_release_sbom(self.root)

    def test_unexpected_lock_fails_closed(self):
        extra = self.root / "newcrate/Cargo.lock"
        extra.parent.mkdir(parents=True)
        extra.write_text(CARGO_LOCK)
        with self.assertRaisesRegex(ValueError, "unexpected lockfile"):
            build_release_sbom(self.root)

    def test_unhashed_python_pin_fails_closed(self):
        (self.root / "services/quant-api/requirements-lock.txt").write_text("anyio==4.16.0\n")
        with self.assertRaises(ValueError):
            build_release_sbom(self.root)

    def test_npm_without_integrity_fails_closed(self):
        lock = json.loads(NPM_LOCK)
        del lock["packages"]["node_modules/left-pad"]["integrity"]
        (self.root / "apps/web/package-lock.json").write_text(json.dumps(lock))
        with self.assertRaisesRegex(ValueError, "integrity"):
            build_release_sbom(self.root)

    def test_conflicting_cargo_checksum_fails_closed(self):
        path = self.root / "crates/risk-kernel/Cargo.lock"
        path.write_text(CARGO_LOCK.replace(CHECKSUM, "ef" * 32))
        with self.assertRaisesRegex(ValueError, "conflicting hashes"):
            build_release_sbom(self.root)


if __name__ == "__main__":
    unittest.main()
