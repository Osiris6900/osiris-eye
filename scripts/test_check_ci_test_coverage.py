"""The coverage ratchet must catch unexercised tests and stale allowlists."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import check_ci_test_coverage as coverage


def make_root(temp: str, workflow: str, files: dict[str, str]) -> Path:
    root = Path(temp)
    workflows = root / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(workflow, encoding="utf-8")
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return root


WORKFLOW = """name: CI
on: [push]
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: python scripts/test_alpha.py
      - run: python -m unittest discover -s scripts -p 'test_check_*.py' -v
      - run: pytest -q services/quant-api/tests
      - run: cargo test --locked --manifest-path crates/kernel/Cargo.toml
"""


class CoverageTests(unittest.TestCase):
    def check(self, workflow=WORKFLOW, files=None):
        files = files if files is not None else {
            "scripts/test_alpha.py": "",
            "scripts/test_check_beta.py": "",
            "services/quant-api/tests/test_gamma.py": "",
            "crates/kernel/Cargo.toml": "",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = make_root(temp, workflow, files)
            with mock.patch.object(coverage, "TEST_ALLOWLIST", {}), mock.patch.object(
                coverage, "MANIFEST_ALLOWLIST", {}
            ), mock.patch.object(
                coverage, "PENDING_TEST_WIRING", frozenset()
            ), mock.patch.object(
                coverage, "PENDING_MANIFEST_WIRING", frozenset()
            ):
                return coverage.check(root)

    def test_explicit_discover_and_pytest_dir_coverage(self):
        self.assertEqual(self.check(), [])

    def test_uncovered_test_fails(self):
        files = {
            "scripts/test_alpha.py": "",
            "scripts/test_orphan.py": "",
            "crates/kernel/Cargo.toml": "",
        }
        errors = self.check(files=files)
        self.assertTrue(any("test_orphan.py" in e for e in errors), errors)

    def test_path_trigger_and_py_compile_do_not_count(self):
        workflow = WORKFLOW.replace(
            "on: [push]",
            "on:\n  pull_request:\n    paths: [\"scripts/test_orphan.py\"]",
        ) + "      - run: python -m py_compile scripts/test_orphan.py\n"
        files = {
            "scripts/test_alpha.py": "",
            "scripts/test_orphan.py": "",
            "crates/kernel/Cargo.toml": "",
        }
        errors = self.check(workflow=workflow, files=files)
        self.assertTrue(any("test_orphan.py" in e for e in errors), errors)

    def test_pytest_single_file_does_not_cover_its_directory(self):
        workflow = WORKFLOW + "      - run: python -m pytest -q scripts/test_alpha.py\n"
        files = {
            "scripts/test_alpha.py": "",
            "scripts/test_orphan.py": "",
            "crates/kernel/Cargo.toml": "",
        }
        errors = self.check(workflow=workflow, files=files)
        self.assertTrue(any("test_orphan.py" in e for e in errors), errors)

    def test_uncovered_manifest_fails(self):
        files = {
            "scripts/test_alpha.py": "",
            "crates/kernel/Cargo.toml": "",
            "apps/gui/Cargo.toml": "",
        }
        errors = self.check(files=files)
        self.assertTrue(any("apps/gui/Cargo.toml" in e for e in errors), errors)

    def test_stale_allowlist_entry_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = make_root(temp, WORKFLOW, {"scripts/test_alpha.py": "",
                                              "crates/kernel/Cargo.toml": ""})
            with mock.patch.object(
                coverage, "TEST_ALLOWLIST", {"scripts/test_alpha.py": "x"}
            ), mock.patch.object(coverage, "MANIFEST_ALLOWLIST", {}), \
                    mock.patch.object(coverage, "PENDING_TEST_WIRING",
                                      frozenset()), \
                    mock.patch.object(coverage, "PENDING_MANIFEST_WIRING",
                                      frozenset()):
                errors = coverage.check(root)
        self.assertTrue(any("stale TEST_ALLOWLIST" in e for e in errors), errors)

    def check_pending(self, pending_tests, pending_manifests=frozenset()):
        files = {
            "scripts/test_alpha.py": "",
            "scripts/test_orphan.py": "",
            "crates/kernel/Cargo.toml": "",
            "apps/gui/Cargo.toml": "",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = make_root(temp, WORKFLOW, files)
            with mock.patch.object(coverage, "TEST_ALLOWLIST", {}), \
                    mock.patch.object(coverage, "MANIFEST_ALLOWLIST", {}), \
                    mock.patch.object(coverage, "PENDING_TEST_WIRING",
                                      pending_tests), \
                    mock.patch.object(coverage, "PENDING_MANIFEST_WIRING",
                                      pending_manifests):
                return coverage.check(root)

    def test_pending_wiring_exact_match_passes(self):
        errors = self.check_pending(
            frozenset({"scripts/test_orphan.py"}),
            frozenset({"apps/gui/Cargo.toml"}))
        self.assertEqual(errors, [])

    def test_new_gap_beyond_pending_baseline_fails(self):
        errors = self.check_pending(frozenset())
        self.assertTrue(any("test_orphan.py" in e for e in errors), errors)
        self.assertTrue(any("apps/gui/Cargo.toml" in e for e in errors),
                        errors)

    def test_stale_pending_entry_fails_so_baseline_only_shrinks(self):
        # test_alpha.py is covered by the workflow: listing it as pending
        # must fail, forcing removal once a suite is wired up.
        errors = self.check_pending(
            frozenset({"scripts/test_orphan.py", "scripts/test_alpha.py"}),
            frozenset({"apps/gui/Cargo.toml", "crates/kernel/Cargo.toml"}))
        self.assertTrue(any("stale PENDING_TEST_WIRING" in e
                            and "test_alpha.py" in e for e in errors), errors)
        self.assertTrue(any("stale PENDING_MANIFEST_WIRING" in e
                            for e in errors), errors)

    def test_real_repository_is_fully_covered(self):
        self.assertEqual(coverage.check(coverage.ROOT), [])


if __name__ == "__main__":
    unittest.main()
