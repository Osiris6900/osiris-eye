"""The coverage ratchet must catch unexercised tests and stale allowlists."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import check_ci_test_coverage as coverage
import check_rust_aux_compile_wiring as aux_wiring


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
            # Mentions that execute something else (or nothing) must not
            # count: argument to another script, python -c string,
            # heredoc body, collect-only, ignored/deselected target,
            # and a shell function that is never called.
            "      - run: python scripts/test_alpha.py scripts/test_orphan.py\n",
            "      - run: python -c \"print('scripts/test_orphan.py')\"\n",
            "      - run: |\n          cat <<'EOF'\n          python scripts/test_orphan.py\n          EOF\n",
            "      - run: python -m pytest --collect-only scripts/test_orphan.py\n",
            "      - run: python -m pytest --ignore=scripts/test_orphan.py scripts/\n",
            "      - run: python -m pytest --deselect scripts/test_orphan.py scripts/test_orphan.py\n",
            "      - run: run_it() { python scripts/test_orphan.py; }\n",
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

    def test_unittest_module_and_shell_wrapper_execution_count(self):
        # Real execution forms the ratchet previously missed: a dotted
        # unittest module, and a .mjs test run by a shell wrapper a
        # gating step executes (scripts/run_platform20_browser.sh).
        files = {
            "scripts/test_alpha.py": "",
            "scripts/test_module.py": "",
            "scripts/test_browser.mjs": "",
            "scripts/run_browser.sh": "node scripts/test_browser.mjs\n",
            "crates/kernel/Cargo.toml": "",
        }
        workflow = WORKFLOW + (
            "      - run: python -m unittest scripts.test_module\n"
            "      - run: bash scripts/run_browser.sh\n"
        )
        self.assertEqual(self.check(workflow=workflow, files=files), [])
        # Without the wrapper step the .mjs suite is uncovered, not
        # invisible to the ratchet.
        errors = self.check(
            workflow=WORKFLOW
            + "      - run: python -m unittest scripts.test_module\n",
            files=files)
        self.assertTrue(any("test_browser.mjs" in e for e in errors), errors)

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


    def test_pytest_keyword_selection_does_not_cover_target(self):
        workflow = WORKFLOW.replace(
            "pytest -q services/quant-api/tests",
            "pytest -q services/quant-api/tests -k 'not gamma'")
        self.assertTrue(self.check(workflow))

    def test_unittest_keyword_selection_does_not_cover_discover(self):
        workflow = WORKFLOW.replace(
            "-p 'test_check_*.py' -v", "-p 'test_check_*.py' -k beta -v")
        self.assertTrue(self.check(workflow))

    def test_backgrounded_test_does_not_cover(self):
        workflow = WORKFLOW.replace(
            "python scripts/test_alpha.py",
            "python scripts/test_alpha.py & exit 0")
        self.assertTrue(self.check(workflow))

    def test_expression_masked_step_does_not_cover(self):
        workflow = WORKFLOW.replace(
            "      - run: python scripts/test_alpha.py",
            "      - run: python scripts/test_alpha.py\n"
            "        continue-on-error: ${{ true || false }}")
        self.assertTrue(self.check(workflow))

    def test_expression_disabled_step_does_not_cover(self):
        workflow = WORKFLOW.replace(
            "      - run: python scripts/test_alpha.py",
            "      - if: ${{ false && true }}\n"
            "        run: python scripts/test_alpha.py")
        self.assertTrue(self.check(workflow))


class RustAuxCompileWiringTests(unittest.TestCase):
    """angel-desktop + fuzz manifests: static wiring stays consistent.

    These live in this already-CI-covered suite on purpose: a new
    test_*.py file would need PENDING_WORKFLOW_WIRING registration, whose
    ceiling is shrink-only.
    """

    def copy_aux_tree(self, temp: str) -> Path:
        root = Path(temp)
        for rel in (
            "apps/angel-desktop/Cargo.toml",
            "apps/angel-desktop/Cargo.lock",
            "services/p2p-node/src/angel_desktop.rs",
            "services/p2p-node/fuzz/Cargo.toml",
            "services/p2p-node/fuzz/Cargo.lock",
        ):
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(coverage.ROOT / rel, dest)
        for name in aux_wiring.FUZZ_TARGETS:
            for rel in (
                f"services/p2p-node/fuzz/fuzz_targets/{name}.rs",
            ):
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(coverage.ROOT / rel, dest)
            corpus = root / "services/p2p-node/fuzz/corpus" / name
            corpus.mkdir(parents=True, exist_ok=True)
            (corpus / "seed-0.bin").write_bytes(b"\x00")
        return root

    def test_real_repository_aux_wiring_is_consistent(self):
        self.assertEqual(aux_wiring.check(coverage.ROOT), [])
        # Both manifests stay allowlisted (not workflow-built) until the
        # owner applies the rust-aux job; the ratchet then forces removal.
        self.assertEqual(
            set(coverage.MANIFEST_ALLOWLIST),
            {aux_wiring.ANGEL_MANIFEST, aux_wiring.FUZZ_MANIFEST},
        )
        for reason in coverage.MANIFEST_ALLOWLIST.values():
            self.assertIn("check_rust_aux_compile_wiring.py", reason)
            self.assertIn("RUST_AUX_COMPILE_WIRING.md", reason)

    def test_compile_commands_are_exact_and_locked(self):
        self.assertEqual(
            aux_wiring.COMMANDS["angel"],
            ["cargo", "check", "--locked", "--manifest-path",
             "apps/angel-desktop/Cargo.toml", "--all-targets"],
        )
        self.assertEqual(
            aux_wiring.COMMANDS["fuzz"],
            ["cargo", "check", "--locked", "--manifest-path",
             "services/p2p-node/fuzz/Cargo.toml", "--bins"],
        )

    def test_missing_corpus_seed_and_target_drift_fail(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.copy_aux_tree(temp)
            self.assertEqual(aux_wiring.check(root), [])
            (root / "services/p2p-node/fuzz/corpus/decode_observation"
             / "seed-0.bin").unlink()
            errors = aux_wiring.check(root)
            self.assertTrue(
                any("decode_observation" in e and "corpus" in e for e in errors),
                errors,
            )
        with tempfile.TemporaryDirectory() as temp:
            root = self.copy_aux_tree(temp)
            (root / "services/p2p-node/fuzz/fuzz_targets"
             / "decode_gossip_payload.rs").rename(
                root / "services/p2p-node/fuzz/fuzz_targets/decode_gossip.rs"
            )
            errors = aux_wiring.check(root)
            self.assertTrue(any("fuzz_targets" in e for e in errors), errors)

    def test_angel_bin_source_drift_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = self.copy_aux_tree(temp)
            manifest = root / "apps/angel-desktop/Cargo.toml"
            manifest.write_text(
                manifest.read_text(encoding="utf-8").replace(
                    "../../services/p2p-node/src/angel_desktop.rs",
                    "src/main.rs",
                ),
                encoding="utf-8",
            )
            errors = aux_wiring.check(root)
            self.assertTrue(any("angel_desktop bin path" in e for e in errors), errors)

    def test_execute_fails_closed_without_cargo(self):
        with mock.patch.object(aux_wiring.shutil, "which", return_value=None):
            self.assertEqual(aux_wiring.execute(coverage.ROOT, "all"), 2)

    def test_execute_runs_both_commands_in_order(self):
        calls = []

        class Result:
            returncode = 0

        def runner(command, cwd, timeout, check):
            calls.append(command)
            return Result()

        self.assertEqual(
            aux_wiring.execute(coverage.ROOT, "all", runner=runner,
                               cargo="/usr/bin/cargo"),
            0,
        )
        self.assertEqual(
            calls,
            [["/usr/bin/cargo", *aux_wiring.COMMANDS["angel"][1:]],
             ["/usr/bin/cargo", *aux_wiring.COMMANDS["fuzz"][1:]]],
        )


if __name__ == "__main__":
    unittest.main()
