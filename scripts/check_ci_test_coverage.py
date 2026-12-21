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
    for rel in sorted(all_tests - covered - set(TEST_ALLOWLIST)):
        errors.append(f"test not exercised by any workflow run step: {rel}")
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
    print("CI test coverage OK: every test file and Cargo manifest is exercised or allowlisted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
