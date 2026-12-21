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
            ), mock.patch.object(coverage, "PENDING_WORKFLOW_WIRING", {}):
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
                    mock.patch.object(coverage, "PENDING_WORKFLOW_WIRING", {}):
                errors = coverage.check(root)
        self.assertTrue(any("stale TEST_ALLOWLIST" in e for e in errors), errors)

    def test_pending_wiring_entry_suppresses_only_that_suite(self):
        files = {
            "scripts/test_alpha.py": "",
            "scripts/test_pending.py": "",
            "scripts/test_orphan.py": "",
            "crates/kernel/Cargo.toml": "",
        }
        with tempfile.TemporaryDirectory() as temp:
            root = make_root(temp, WORKFLOW, files)
            with mock.patch.object(coverage, "TEST_ALLOWLIST", {}), \
                    mock.patch.object(coverage, "MANIFEST_ALLOWLIST", {}), \
                    mock.patch.object(
                        coverage, "PENDING_WORKFLOW_WIRING",
                        {"scripts/test_pending.py": "pending"}):
                errors = coverage.check(root)
        self.assertTrue(any("test_orphan.py" in e for e in errors), errors)
        self.assertFalse(any("test_pending.py" in e for e in errors), errors)

    def test_stale_pending_wiring_entry_fails_when_covered(self):
        # Once workflow wiring lands, the pending entry must be removed;
        # leaving it would silently re-exempt the suite if wiring broke.
        with tempfile.TemporaryDirectory() as temp:
            root = make_root(temp, WORKFLOW, {"scripts/test_alpha.py": "",
                                              "crates/kernel/Cargo.toml": ""})
            with mock.patch.object(coverage, "TEST_ALLOWLIST", {}), \
                    mock.patch.object(coverage, "MANIFEST_ALLOWLIST", {}), \
                    mock.patch.object(
                        coverage, "PENDING_WORKFLOW_WIRING",
                        {"scripts/test_alpha.py": "pending",
                         "scripts/test_gone.py": "pending"}):
                errors = coverage.check(root)
        self.assertTrue(
            any("stale PENDING_WORKFLOW_WIRING" in e and "test_alpha" in e
                for e in errors), errors)
        self.assertTrue(
            any("stale PENDING_WORKFLOW_WIRING" in e and "test_gone" in e
                for e in errors), errors)
    def test_mention_without_execution_does_not_count(self):
        # echo/comment/cat mentions, masked failures, dead code and
        # failure-swallowing steps must not mark a test as exercised.
        variants = [
            "      - run: echo scripts/test_orphan.py\n",
            "      - run: python scripts/test_alpha.py # scripts/test_orphan.py\n",
            "      - run: python scripts/test_orphan.py || true\n",
            "      - run: python scripts/test_orphan.py; true\n",
            "      - run: false && python scripts/test_orphan.py\n",
            "      - run: |\n          set +e\n          python scripts/test_orphan.py\n",
            "      - run: |\n          if false; then\n            python scripts/test_orphan.py\n          fi\n",
            "      - if: false\n        run: python scripts/test_orphan.py\n",
            "      - continue-on-error: true\n        run: python scripts/test_orphan.py\n",
        ]
        files = {
            "scripts/test_alpha.py": "",
            "scripts/test_orphan.py": "",
            "crates/kernel/Cargo.toml": "",
        }
        for variant in variants:
            with self.subTest(variant=variant):
                errors = self.check(workflow=WORKFLOW + variant, files=files)
                self.assertTrue(any("test_orphan.py" in e for e in errors), errors)

    def test_disabled_job_and_dispatch_only_workflow_do_not_count(self):
        files = {
            "scripts/test_alpha.py": "",
            "scripts/test_orphan.py": "",
            "crates/kernel/Cargo.toml": "",
        }
        dead_job = WORKFLOW + (
            "  dead:\n    if: false\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: python scripts/test_orphan.py\n"
        )
        errors = self.check(workflow=dead_job, files=files)
        self.assertTrue(any("test_orphan.py" in e for e in errors), errors)
        dispatch_only = WORKFLOW.replace("on: [push]", "on: [workflow_dispatch]")
        errors = self.check(workflow=dispatch_only, files=files)
        self.assertTrue(errors, "dispatch-only coverage must not pass")

    def test_same_basename_in_another_directory_is_not_covered(self):
        files = {
            "scripts/test_alpha.py": "",
            "tests/test_alpha.py": "",
            "crates/kernel/Cargo.toml": "",
        }
        errors = self.check(files=files)
        self.assertTrue(any("tests/test_alpha.py" in e for e in errors), errors)
        self.assertFalse(any("scripts/test_alpha.py" in e for e in errors), errors)

    def test_cargo_metadata_does_not_cover_a_manifest(self):
        workflow = WORKFLOW + (
            "      - run: cargo metadata --manifest-path apps/gui/Cargo.toml\n"
            "      - run: echo cargo test --manifest-path apps/other/Cargo.toml\n"
        )
        files = {
            "scripts/test_alpha.py": "",
            "crates/kernel/Cargo.toml": "",
            "apps/gui/Cargo.toml": "",
            "apps/other/Cargo.toml": "",
        }
        errors = self.check(workflow=workflow, files=files)
        self.assertTrue(any("apps/gui/Cargo.toml" in e for e in errors), errors)
        self.assertTrue(any("apps/other/Cargo.toml" in e for e in errors), errors)


    def test_real_repository_is_fully_covered(self):
        self.assertEqual(coverage.check(coverage.ROOT), [])


if __name__ == "__main__":
    unittest.main()
