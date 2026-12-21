#!/usr/bin/env python3
"""Fail if a merged test file or Cargo manifest is not exercised by CI.

Coverage is derived only from workflow ``run:`` commands (path triggers do
not count, and ``py_compile`` syntax checks do not count as execution):

* an explicit ``test_*.py`` filename in a run command;
* a ``unittest discover -s <dir> -p '<pattern>'`` selection;
* a ``pytest`` directory target (``services/quant-api/tests``);
* the module-name tuples in ``new-platform-modules-tests.yml``, which build
  ``scripts/test_<name>.py`` dynamically;
* a ``cargo ... --manifest-path <path>`` invocation for Rust manifests.

Anything else must be named in an allowlist below with the reason it cannot
run in CI. Allowlist entries are a ratchet: an entry for a file that no
longer exists, or that is now covered, fails the check so the list cannot
silently rot. This never substitutes for the tests themselves passing.

PENDING_WIRING below is a different, temporary ratchet: test files that
*can* run in CI (verified locally, 2026-12-22: every entry passes under
pytest) but that no workflow exercises yet, because the automation that
maintains this repository cannot push ``.github/workflows`` changes
(GitHub App lacks the workflows permission; see #571). It is an exact-match
baseline, not an exemption: a gap not listed here fails, and an entry that
becomes covered (or whose file disappears) also fails until it is removed,
so the list can only shrink. Wiring these suites into a workflow and
deleting their entries is the pending owner action.
"""
from __future__ import annotations

import argparse
import fnmatch
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

# Test files that genuinely cannot execute on a single CI runner. Each entry
# must say where the behaviour is exercised instead, if anywhere.
TEST_ALLOWLIST = {
    "scripts/test_p2p_cross_host_ssh.py": (
        "requires a second SSH-reachable host with the release binary; "
        "syntax-checked in ci.yml and superseded for automated runs by "
        "test_p2p_cross_host_e2ee_ssh.py in p2p-real-cross-host-e2ee.yml"
    ),
}

# Cargo manifests not built/tested by any workflow.
MANIFEST_ALLOWLIST = {
    "apps/angel-desktop/Cargo.toml": (
        "GUI desktop wrapper (eframe/x11/wayland) with no committed "
        "Cargo.lock; needs system GUI libraries absent from CI runners. "
        "Its bin source lives in services/p2p-node/src/angel_desktop.rs."
    ),
    "services/p2p-node/fuzz/Cargo.toml": (
        "libFuzzer harnesses (cargo-fuzz/nightly, not a completed fuzz "
        "campaign); decoder behaviour is exercised offline by "
        "scripts/test_run_p2p_wire_fuzz_smoke.py in ci.yml and its "
        "Cargo.lock is audited in dependency-security.yml."
    ),
}

# Known CI-coverage gaps awaiting workflow wiring (see module docstring).
# Exact-match baseline as of main 33f07a2 (#571 ratchet): 36 test files and
# one vendored manifest. Do not add entries to make a new gap pass -- wire
# the suite into a workflow instead. Remove an entry in the same change
# that wires it up; the checker fails on stale entries.
PENDING_TEST_WIRING = frozenset({
    "scripts/test_admin_disclosure_negative_180.py",
    "scripts/test_audit_ci_action_pins.py",
    "scripts/test_backtest_cost_gate.py",
    "scripts/test_check_ci_test_coverage.py",
    "scripts/test_check_ghost_keyless_consistency.py",
    "scripts/test_check_integrated_paper_release.py",
    "scripts/test_check_license_provenance.py",
    "scripts/test_check_market_data_contract.py",
    "scripts/test_check_master_integration.py",
    "scripts/test_check_operator_permissions.py",
    "scripts/test_check_p2p_release_evidence.py",
    "scripts/test_check_p2p_self_heal_health.py",
    "scripts/test_check_paper_ledger.py",
    "scripts/test_check_python_lock.py",
    "scripts/test_check_staging_config.py",
    "scripts/test_independent_paper_risk.py",
    "scripts/test_model_risk_review_pack.py",
    "scripts/test_p2p_benchmark.py",
    "scripts/test_p2p_fault_injection.py",
    "scripts/test_p2p_multihost_classification.py",
    "scripts/test_p2p_rejection_diagnostics.py",
    "scripts/test_p2p_soak_acceptance_176.py",
    "scripts/test_paper_e2e_integration.py",
    "scripts/test_paper_order_idempotency.py",
    "scripts/test_paper_order_journal.py",
    "scripts/test_paper_order_ledger.py",
    "scripts/test_run_p2p_wire_fuzz_smoke.py",
    "scripts/test_scan_committed_secrets.py",
    "scripts/test_soak_measurement_class_regression.py",
    "scripts/test_summarize_p2p_soak_evidence.py",
    "scripts/test_validate_event_provenance.py",
    "scripts/test_validate_market_ticks.py",
    "scripts/test_validate_p2p_release_evidence.py",
    "scripts/test_workstream_status_evidence.py",
    "tests/test_p2p_health_history_gates.py",
    "tests/test_paper_ledger_accounting_gates.py",
})

PENDING_MANIFEST_WIRING = frozenset({
    "services/p2p-node/vendor/netlink-packet-core/Cargo.toml",  # vendored third-party crate; compiled via services/p2p-node, its own tests unwired
})

TEST_GLOBS = (
    "scripts/test_*.py",
    "tests/test_*.py",
    "services/quant-api/tests/test_*.py",
    "deploy/**/test_*.py",
)

TEST_NAME = re.compile(r"test_[A-Za-z0-9_]+\.py")
DISCOVER = re.compile(
    r"unittest\s+discover\s+-s\s+(\S+)\s+-p\s+['\"]([^'\"]+)['\"]"
)
MANIFEST_PATH = re.compile(r"--manifest-path\s+(\S+)")
QUOTED_NAME = re.compile(r"['\"]([a-z][a-z0-9_]*)['\"]")


def run_commands(root: Path) -> dict[str, list[str]]:
    """Map workflow filename -> its run: command strings."""
    workflows = root / ".github" / "workflows"
    commands: dict[str, list[str]] = {}
    for path in sorted(workflows.glob("*.yml")) + sorted(workflows.glob("*.yaml")):
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        found: list[str] = []

        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "run" and isinstance(value, str):
                        found.append(value)
                    else:
                        walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(data)
        commands[path.name] = found
    return commands


def covered_tests(root: Path, commands: dict[str, list[str]]) -> set[str]:
    covered: set[str] = set()
    all_tests = {
        path.relative_to(root).as_posix()
        for pattern in TEST_GLOBS
        for path in root.glob(pattern)
    }
    by_name: dict[str, list[str]] = {}
    for rel in all_tests:
        by_name.setdefault(Path(rel).name, []).append(rel)

    for workflow, runs in commands.items():
        for run in runs:
            for line in run.splitlines():
                if "py_compile" in line:
                    continue  # syntax check only, not execution
                for name in TEST_NAME.findall(line):
                    covered.update(by_name.get(name, []))
                for directory, pattern in DISCOVER.findall(line):
                    for rel in all_tests:
                        if Path(rel).parent.as_posix() == directory and fnmatch.fnmatchcase(
                            Path(rel).name, pattern
                        ):
                            covered.add(rel)
                if "pytest" in line:
                    # Only an exact directory target counts; a pytest run of
                    # one file under scripts/ must not cover all of scripts/.
                    targets = {
                        token.strip("'\"").rstrip("/")
                        for token in line.split()
                    }
                    for rel in all_tests:
                        if Path(rel).parent.as_posix() in targets:
                            covered.add(rel)
            if workflow == "new-platform-modules-tests.yml":
                # Required/pending tuples name modules; the workflow runs
                # scripts/test_<name>.py for each and fails if it is absent.
                for name in QUOTED_NAME.findall(run):
                    rel = f"scripts/test_{name}.py"
                    if rel in all_tests:
                        covered.add(rel)
    return covered


def covered_manifests(commands: dict[str, list[str]]) -> set[str]:
    covered: set[str] = set()
    for runs in commands.values():
        for run in runs:
            covered.update(MANIFEST_PATH.findall(run))
    return covered


def check(root: Path) -> list[str]:
    root = Path(root)
    if not (root / ".github" / "workflows").is_dir():
        return ["no .github/workflows directory found"]
    commands = run_commands(root)
    if not commands:
        return ["no workflow YAML files found"]
    errors: list[str] = []

    all_tests = {
        path.relative_to(root).as_posix()
        for pattern in TEST_GLOBS
        for path in root.glob(pattern)
    }
    covered = covered_tests(root, commands)
    test_gaps = all_tests - covered - set(TEST_ALLOWLIST)
    for rel in sorted(test_gaps - PENDING_TEST_WIRING):
        errors.append(f"test not exercised by any workflow run step: {rel}")
    for rel in sorted(PENDING_TEST_WIRING - test_gaps):
        errors.append(
            "stale PENDING_TEST_WIRING entry (now covered or file gone; "
            f"remove it): {rel}")
    for rel in sorted(TEST_ALLOWLIST):
        if rel not in all_tests:
            errors.append(f"stale TEST_ALLOWLIST entry (file gone): {rel}")
        elif rel in covered:
            errors.append(f"stale TEST_ALLOWLIST entry (now covered): {rel}")

    manifests = {
        path.relative_to(root).as_posix()
        for path in root.rglob("Cargo.toml")
        if "target" not in path.relative_to(root).parts
    }
    built = covered_manifests(commands)
    manifest_gaps = manifests - built - set(MANIFEST_ALLOWLIST)
    for rel in sorted(manifest_gaps - PENDING_MANIFEST_WIRING):
        errors.append(f"Cargo manifest not built/tested by any workflow: {rel}")
    for rel in sorted(PENDING_MANIFEST_WIRING - manifest_gaps):
        errors.append(
            "stale PENDING_MANIFEST_WIRING entry (now covered or file "
            f"gone; remove it): {rel}")
    for rel in sorted(MANIFEST_ALLOWLIST):
        if rel not in manifests:
            errors.append(f"stale MANIFEST_ALLOWLIST entry (file gone): {rel}")
        elif rel in built:
            errors.append(f"stale MANIFEST_ALLOWLIST entry (now covered): {rel}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args(argv)
    errors = check(Path(args.root))
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        print(f"CI test coverage check failed: {len(errors)} gap(s)", file=sys.stderr)
        return 1
    print("CI test coverage OK: every test file and Cargo manifest is "
          "exercised, allowlisted, or in the exact-match PENDING_WIRING "
          f"baseline ({len(PENDING_TEST_WIRING)} tests, "
          f"{len(PENDING_MANIFEST_WIRING)} manifests awaiting workflow "
          "wiring; the baseline may only shrink)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
