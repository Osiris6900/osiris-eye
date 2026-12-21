#!/usr/bin/env python3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_p2p_known_vulnerable_locks as ratchet

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "services/p2p-node/Cargo.lock"


def lock_text(packages):
    lines = ["version = 4", ""]
    for name, version in packages:
        lines += [
            "[[package]]", f'name = "{name}"', f'version = "{version}"',
            'source = "registry+https://github.com/rust-lang/crates.io-index"',
            'checksum = "' + "a" * 64 + '"', "",
        ]
    return "\n".join(lines)


class VulnerableLockRatchetTests(unittest.TestCase):
    def inspect(self, packages):
        return ratchet.inspect(tomllib.loads(lock_text(packages)))

    def test_versions_below_the_fix_line_are_blocked(self):
        blocked, maintenance = self.inspect([
            ("hickory-proto", "0.25.2"),
            ("hickory-resolver", "0.26.1"),
            ("hickory-net", "0.26.0"),
            ("yamux", "0.12.1"),
            ("yamux", "0.13.9"),
            ("yamux", "0.14.1"),
            ("libsqlite3-sys", "0.30.1"),
            ("libsqlite3-sys", "0.38.2"),
            ("snow", "0.10.0"),
            ("curve25519-dalek", "5.0.0"),
            ("serde_json", "1.0.154"),
            ("paste", "1.0.15"),
        ])
        self.assertEqual(
            [(name, version) for name, version, _floor, _advisory in blocked],
            [
                ("hickory-proto", "0.25.2"),
                ("hickory-resolver", "0.26.1"),
                ("hickory-net", "0.26.0"),
                ("yamux", "0.12.1"),
                ("yamux", "0.13.9"),
                ("libsqlite3-sys", "0.30.1"),
                ("libsqlite3-sys", "0.38.2"),
                ("snow", "0.10.0"),
                ("curve25519-dalek", "5.0.0"),
                ("serde_json", "1.0.154"),
                ("paste", "1.0.15"),
            ],
        )
        self.assertEqual(maintenance, [])

    def test_fixed_lines_pass_and_any_paste_version_is_blocked(self):
        blocked, maintenance = self.inspect([
            ("hickory-proto", "0.26.1"),
            ("hickory-resolver", "0.26.2"),
            ("hickory-resolver", "0.26.10"),
            ("hickory-net", "0.26.1"),
            ("yamux", "0.13.10"),
            ("libsqlite3-sys", "0.39.0"),
            ("libsqlite3-sys", "0.39.1"),
            ("snow", "0.10.2"),
            ("curve25519-dalek", "5.1.0"),
            ("serde_json", "1.0.157"),
        ])
        self.assertEqual(blocked, [])
        self.assertEqual(maintenance, [])
        for version in ("0.1.0", "1.0.15", "9.9.9"):
            blocked, _maintenance = self.inspect([("paste", version)])
            self.assertEqual(
                [(name, ver) for name, ver, _floor, _advisory in blocked],
                [("paste", version)],
            )

    def test_prereleases_and_noncanonical_versions_do_not_pass(self):
        samples = [
            "0.26.1-beta.1",
            "0.26.3-alpha.1",
            "0.14.0-rc.1",
            "0.13.10-0",
            "0.14.1+build.1",
            "0.14.01",
            "v0.14.1",
            "0.14.1 ",
            "latest",
            "",
        ]
        for version in samples:
            blocked, _maintenance = self.inspect([("yamux", version), ("hickory-proto", version)])
            self.assertEqual(
                [item[1] for item in blocked],
                [version, version],
                version,
            )
        blocked, _maintenance = self.inspect([("libsqlite3-sys", "0.39.0-rc.1")])
        self.assertEqual([item[1] for item in blocked], ["0.39.0-rc.1"])
        completed = subprocess.run(
            [sys.executable, str(Path(ratchet.__file__)), str(self._write([("yamux", "0.14.0-rc.1")]))],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("not a stable release", completed.stdout)
        self.assertNotIn("ratchet passed", completed.stdout)

    def _write(self, packages):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "Cargo.lock"
        path.write_text(lock_text(packages))
        return path

    def test_fixed_version_from_non_registry_source_is_blocked(self):
        # A git/path/vendored copy claiming the fixed version is not bound
        # to the reviewed crates.io release.
        for package in (
            {"name": "hickory-proto", "version": "0.26.1",
             "source": "git+https://example.invalid/fork#abc"},
            {"name": "hickory-proto", "version": "0.26.1"},
            {"name": "hickory-proto", "version": "0.26.1",
             "source": "registry+https://github.com/rust-lang/crates.io-index"},
        ):
            blocked, _maintenance = ratchet.inspect({"package": [package]})
            self.assertEqual(len(blocked), 1, package)
            self.assertIn("non-registry", blocked[0][3])

    def test_malformed_lock_fails_closed(self):
        with self.assertRaises(ValueError):
            ratchet.inspect({"package": [{"name": "yamux"}]})

    def test_current_p2p_lock_keeps_patched_versions(self):
        blocked, maintenance = ratchet.inspect(tomllib.loads(LOCK.read_text()))
        self.assertEqual(blocked, [])
        self.assertEqual(maintenance, [])
        present = {
            (package["name"], package["version"])
            for package in tomllib.loads(LOCK.read_text())["package"]
        }
        self.assertTrue({
            ("hickory-proto", "0.26.3"),
            ("hickory-resolver", "0.26.3"),
            ("hickory-net", "0.26.3"),
            ("yamux", "0.14.1"),
            ("libsqlite3-sys", "0.39.1"),
            ("rusqlite", "0.41.1"),
        }.issubset(present))
        self.assertFalse(present & {
            ("hickory-proto", "0.25.2"),
            ("hickory-resolver", "0.25.2"),
            ("yamux", "0.12.1"),
            ("yamux", "0.13.10"),
            ("libsqlite3-sys", "0.30.1"),
            ("libsqlite3-sys", "0.38.2"),
            ("rusqlite", "0.32.1"),
        })
        self.assertNotIn("paste", {name for name, _version in present})
        self.assertIn(("pastey", "0.2.3"), present)
        completed = subprocess.run(
            [sys.executable, str(Path(ratchet.__file__)), str(LOCK)],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertNotIn("REVIEW:", completed.stdout)
        self.assertNotIn("BLOCK:", completed.stdout)

    def test_cli_rejects_a_vulnerable_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Cargo.lock"
            path.write_text(lock_text([("yamux", "0.12.1")]))
            completed = subprocess.run(
                [sys.executable, str(Path(ratchet.__file__)), str(path)],
                check=False, capture_output=True, text=True,
            )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("BLOCK: yamux 0.12.1:", completed.stdout)
        self.assertIn("fixed in 0.13.10", completed.stdout)


if __name__ == "__main__":
    unittest.main()
