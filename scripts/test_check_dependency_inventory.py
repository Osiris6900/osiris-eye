import json
import tempfile
import unittest
from pathlib import Path
from check_dependency_inventory import REQUIRED, validate


def write_inventory(root: Path, npm_packages=None):
    for name in REQUIRED:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if name.endswith("Cargo.lock"):
            path.write_text(
                'version = 4\n\n[[package]]\nname = "demo"\nversion = "1.0.0"\n'
            )
        elif name.endswith("pyproject.toml"):
            path.write_text('[project]\nname = "api"\nversion = "0.1.0"\n')
        elif name.endswith("package.json"):
            path.write_text(json.dumps({"name": "web", "version": "0.1.0"}))
        elif name.endswith("requirements-lock.txt"):
            path.write_text("demo==1.0.0 --hash=sha256:" + "a" * 64 + "\n")
    npm = root / "apps/web/package-lock.json"
    npm.write_text(json.dumps({
        "name": "web", "version": "0.1.0",
        "lockfileVersion": 3,
        "packages": npm_packages if npm_packages is not None else {
            "": {"name": "web", "version": "0.1.0"},
            "node_modules/demo": {
                "version": "1.0.0", "license": "MIT",
                "resolved": "https://registry.npmjs.org/demo/-/demo-1.0.0.tgz",
                "integrity": "sha512-" + "A" * 88,
            },
        },
    }))


class DependencyInventoryTests(unittest.TestCase):
    def test_missing_files_fail(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(validate(root))

    def test_valid_inventory(self):
        with tempfile.TemporaryDirectory() as root:
            write_inventory(Path(root))
            self.assertEqual(validate(root), [])

    def test_empty_npm_graph_fails(self):
        # A version number plus an empty packages mapping is not a graph.
        with tempfile.TemporaryDirectory() as root:
            write_inventory(Path(root), npm_packages={})
            self.assertTrue(validate(root))

    def test_missing_secondary_lock_fails(self):
        # Locks beyond the p2p root are inventoried too.
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            write_inventory(root)
            (root / "crates/risk-kernel/Cargo.lock").unlink()
            self.assertTrue(any("risk-kernel" in e for e in validate(root)))

    def test_invalid_npm_graph_fails(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            write_inventory(root)
            (root / "apps/web/package-lock.json").write_text("{}")
            self.assertTrue(validate(root))

    def test_npm_package_without_integrity_fails(self):
        with tempfile.TemporaryDirectory() as root:
            write_inventory(Path(root), npm_packages={
                "": {"name": "web", "version": "0.1.0"},
                "node_modules/demo": {
                    "version": "1.0.0",
                    "resolved": "https://registry.npmjs.org/demo/-/demo-1.0.0.tgz",
                },
            })
            self.assertTrue(any("integrity" in e for e in validate(root)))

    def test_uninventoried_lockfile_fails(self):
        # A new lock (e.g. apps/angel-desktop) must not land silently.
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            write_inventory(root)
            extra = root / "apps/angel-desktop/Cargo.lock"
            extra.parent.mkdir(parents=True)
            extra.write_text('version = 4\n\n[[package]]\nname = "x"\nversion = "1.0.0"\n')
            self.assertTrue(any("angel-desktop" in e for e in validate(root)))

    def test_registry_cargo_package_without_checksum_fails(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            write_inventory(root)
            (root / "crates/risk-kernel/Cargo.lock").write_text(
                'version = 4\n\n[[package]]\nname = "demo"\nversion = "1.0.0"\n'
                'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
            )
            self.assertTrue(any("checksum" in e for e in validate(root)))

    def test_unhashed_python_pin_fails(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            write_inventory(root)
            (root / "services/quant-api/requirements-lock.txt").write_text(
                "demo>=1.0.0\n"
            )
            self.assertTrue(any("requirements-lock" in e for e in validate(root)))

    def test_npm_root_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            write_inventory(root)
            manifest = root / "apps/web/package.json"
            manifest.write_text(json.dumps({"name": "web", "version": "9.9.9"}))
            self.assertTrue(any("does not match" in e for e in validate(root)))


if __name__ == "__main__":
    unittest.main()
