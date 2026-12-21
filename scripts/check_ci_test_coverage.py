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

# Offline suites that pass locally but are not yet wired into any
# workflow run step. Wiring them requires editing .github/workflows,
# which the automation GitHub App cannot push (no workflows
# permission); the wiring is pending a human/owner push. This registry
# is a ratchet, not an exemption: an entry that is deleted or becomes
# covered fails the check, and any *new* uncovered suite not listed
# here also fails. Suites verified passing offline 2026-12-22
# (direct execution, or pytest where the suite imports the scripts
# package). Remove entries as workflow wiring lands; do not add new
# entries without the same verification.
_PENDING_REASON = (
    "offline suite verified passing 2026-12-22; workflow wiring "
    "pending .github/workflows push permission"
)
PENDING_WORKFLOW_WIRING = {
    "scripts/test_admin_disclosure_negative_180.py": _PENDING_REASON,
    "scripts/test_audit_ci_action_pins.py": _PENDING_REASON,
    "scripts/test_backtest_cost_gate.py": _PENDING_REASON,
    "scripts/test_check_ci_test_coverage.py": _PENDING_REASON,
    "scripts/test_check_ghost_keyless_consistency.py": _PENDING_REASON,
    "scripts/test_check_integrated_paper_release.py": _PENDING_REASON,
    "scripts/test_check_license_provenance.py": _PENDING_REASON,
    "scripts/test_check_market_data_contract.py": _PENDING_REASON,
    "scripts/test_check_master_integration.py": _PENDING_REASON,
    "scripts/test_check_operator_permissions.py": _PENDING_REASON,
    "scripts/test_check_p2p_release_evidence.py": _PENDING_REASON,
    "scripts/test_check_p2p_self_heal_health.py": _PENDING_REASON,
    "scripts/test_check_paper_ledger.py": _PENDING_REASON,
    "scripts/test_check_python_lock.py": _PENDING_REASON,
    "scripts/test_check_staging_config.py": _PENDING_REASON,
    "scripts/test_generate_release_sbom.py": _PENDING_REASON,
    "scripts/test_independent_paper_risk.py": _PENDING_REASON,
    "scripts/test_model_risk_review_pack.py": _PENDING_REASON,
    "scripts/test_p2p_benchmark.py": _PENDING_REASON,
    "scripts/test_p2p_fault_injection.py": _PENDING_REASON,
    "scripts/test_p2p_multihost_classification.py": _PENDING_REASON,
    "scripts/test_p2p_rejection_diagnostics.py": _PENDING_REASON,
    "scripts/test_p2p_soak_acceptance_176.py": _PENDING_REASON,
    "scripts/test_paper_e2e_integration.py": _PENDING_REASON,
    "scripts/test_paper_order_idempotency.py": _PENDING_REASON,
    "scripts/test_paper_order_journal.py": _PENDING_REASON,
    "scripts/test_paper_order_ledger.py": _PENDING_REASON,
    "scripts/test_reproducible_release_build.py": _PENDING_REASON,
    "scripts/test_run_p2p_wire_fuzz_smoke.py": _PENDING_REASON,
    "scripts/test_scan_committed_secrets.py": _PENDING_REASON,
    "scripts/test_soak_measurement_class_regression.py": _PENDING_REASON,
    "scripts/test_summarize_p2p_soak_evidence.py": _PENDING_REASON,
    "scripts/test_validate_event_provenance.py": _PENDING_REASON,
    "scripts/test_validate_market_ticks.py": _PENDING_REASON,
    "scripts/test_validate_p2p_release_evidence.py": _PENDING_REASON,
    "scripts/test_workstream_status_evidence.py": _PENDING_REASON,
    "tests/test_p2p_health_history_gates.py": _PENDING_REASON,
    "tests/test_paper_ledger_accounting_gates.py": _PENDING_REASON,
}

# Cargo manifests not built/tested by any workflow.
MANIFEST_ALLOWLIST = {
    "apps/angel-desktop/Cargo.toml": (
        "GUI desktop wrapper (eframe/x11/wayland) with no committed "
        "Cargo.lock; needs system GUI libraries absent from CI runners. "
        "Its bin source lives in services/p2p-node/src/angel_desktop.rs."
    ),
    "services/p2p-node/vendor/netlink-packet-core/Cargo.toml": (
        "vendored dependency (see vendor/netlink-packet-core/VENDOR.md); "
        "built and tested as a path dependency of services/p2p-node, "
        "whose manifest is exercised by ci.yml. It has no standalone "
        "CI job and must not be built outside the p2p-node lockfile."
    ),
    "services/p2p-node/fuzz/Cargo.toml": (
        "libFuzzer harnesses (cargo-fuzz/nightly, not a completed fuzz "
        "campaign); decoder behaviour is exercised offline by "
        "scripts/test_run_p2p_wire_fuzz_smoke.py in ci.yml and its "
        "Cargo.lock is audited in dependency-security.yml."
    ),
}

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
    for rel in sorted(
        all_tests - covered - set(TEST_ALLOWLIST) - set(PENDING_WORKFLOW_WIRING)
    ):
        errors.append(f"test not exercised by any workflow run step: {rel}")
    for rel in sorted(TEST_ALLOWLIST):
        if rel not in all_tests:
            errors.append(f"stale TEST_ALLOWLIST entry (file gone): {rel}")
        elif rel in covered:
            errors.append(f"stale TEST_ALLOWLIST entry (now covered): {rel}")
    for rel in sorted(PENDING_WORKFLOW_WIRING):
        if rel not in all_tests:
            errors.append(f"stale PENDING_WORKFLOW_WIRING entry (file gone): {rel}")
        elif rel in covered:
            errors.append(
                f"stale PENDING_WORKFLOW_WIRING entry (now covered; "
                f"remove it): {rel}"
            )
        elif rel in TEST_ALLOWLIST:
            errors.append(f"PENDING_WORKFLOW_WIRING entry also allowlisted: {rel}")

    manifests = {
        path.relative_to(root).as_posix()
        for path in root.rglob("Cargo.toml")
        if "target" not in path.relative_to(root).parts
    }
    built = covered_manifests(commands)
    for rel in sorted(manifests - built - set(MANIFEST_ALLOWLIST)):
        errors.append(f"Cargo manifest not built/tested by any workflow: {rel}")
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
    print(
        "CI test coverage OK: every test file and Cargo manifest is "
        "exercised, allowlisted, or registered pending workflow wiring "
        f"({len(PENDING_WORKFLOW_WIRING)} suite(s) pending; see "
        "PENDING_WORKFLOW_WIRING)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
