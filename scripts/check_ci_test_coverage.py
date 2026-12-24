#!/usr/bin/env python3
"""Fail if a merged test file or Cargo manifest is not exercised by CI.

Coverage is derived only from ``run:`` commands in jobs/steps that can
actually gate a merge, and only where the command plausibly *executes* the
test (path triggers do not count, and ``py_compile`` syntax checks do not
count as execution):

* the workflow must trigger on ``push`` or ``pull_request`` -- a
  ``workflow_dispatch``/``workflow_run``/schedule-only workflow never gates
  a merge, so tests exercised only there are not covered;
* a job or step disabled with a literal-false ``if:`` or masked with
  ``continue-on-error: true`` does not count;
* a mere mention does not count: the test must be the program a segment
  actually executes -- ``python <test>``, a pytest target, a unittest
  module/discover selection, ``node <test>.mjs``, or a test executed by
  a shell wrapper a gating step runs (``bash scripts/run_x.sh``). A test
  named as an argument to another script, inside ``python -c '...'``,
  in a heredoc body, under ``pytest --collect-only``/``--ignore``/
  ``--deselect``, or in a never-called shell function does not count.
  The line must not be a comment or an ``echo``/``printf``/``cat`` line
  and must not mask its exit status (``|| true``, ``; true``,
  ``set +e``, ``if false`` blocks, ``false && ...``); a path-qualified
  target covers only that path (a bare basename covers only when it is
  unique in the tree);
* a ``unittest discover -s <dir> -p '<pattern>'`` selection;
* a ``pytest`` directory target (``services/quant-api/tests``);
* ``npm test`` for the web test files under ``apps/web``;
* the ``required``/``pending`` module-name tuples in
  ``new-platform-modules-tests.yml``, which build ``scripts/test_<name>.py``
  dynamically;
* a ``cargo test|build|check|clippy|run|bench ... --manifest-path <path>``
  invocation for Rust manifests (``cargo metadata``/``generate-lockfile``
  do not build or test anything).

Anything else must be named in an allowlist below with the reason it cannot
run in CI. Allowlist entries are a ratchet: an entry for a file that no
longer exists, or that is now covered, fails the check so the list cannot
silently rot. This never substitutes for the tests themselves passing.
"""
from __future__ import annotations

import argparse
import fnmatch
import re
import shlex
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
    "scripts/test_p2p_cross_host_e2ee_ssh.py": (
        "requires two SSH-reachable hosts; exercised only by the manually "
        "dispatched p2p-real-cross-host-e2ee.yml, which cannot gate a merge"
    ),
    "scripts/test_p2p_three_host_e2ee_ssh.py": (
        "requires three SSH-reachable hosts; exercised only by the manually "
        "dispatched p2p-three-host-e2ee.yml, which cannot gate a merge"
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
_VERIFY_ALL_REASON = (
    "offline suite exercised by the verify_all.py engineering profile; "
    "direct workflow step pending .github/workflows push permission"
)
PENDING_WORKFLOW_WIRING = {
    "scripts/test_check_second_host_matrix_evidence.py": (
        "executed transitively in ci.yml python job via "
        "test_p2p_multihost_classification.py and by the verify_all.py "
        "engineering profile; direct workflow step "
        "pending .github/workflows push permission, see "
        "docs/CI_WORKFLOW_WIRING_PENDING.md"
    ),
    "scripts/test_encrypted_backup_dr.py": (
        "executed transitively in ci.yml python job via "
        "run_paper_service_dr_exercise.py (with the encrypted DR drill + "
        "artifact verifier) and by the verify_all.py engineering "
        "profile; direct workflow step pending "
        ".github/workflows push permission, see "
        "docs/CI_WORKFLOW_WIRING_PENDING.md"
    ),
    "scripts/test_generate_release_sbom.py": _VERIFY_ALL_REASON,
    "scripts/test_reproducible_release_build.py": _VERIFY_ALL_REASON,
    "scripts/test_token_rotation.py": _VERIFY_ALL_REASON,
    "scripts/test_check_second_host_evidence.py": _VERIFY_ALL_REASON,
    "scripts/test_host_auto_evidence.py": _VERIFY_ALL_REASON,
    "scripts/test_network_bootstrap.py": (
        "offline suite verified passing 2026-12-22 and exercised by the "
        "verify_all.py engineering profile (network-bootstrap check); "
        "direct workflow step pending .github/workflows push permission, "
        "see docs/CI_WORKFLOW_WIRING_PENDING.md"
    ),
    "scripts/test_issue_close_readiness.py": (
        "offline suite verified passing 2026-12-22 and exercised by the "
        "verify_all.py engineering profile (issue-close-readiness check); "
        "direct workflow step pending .github/workflows push permission, "
        "see docs/CI_WORKFLOW_WIRING_PENDING.md"
    ),
    "scripts/test_master_integration_preflight.py": _VERIFY_ALL_REASON,
    "scripts/test_verify_paper_service_dr_artifacts.py": _VERIFY_ALL_REASON,
    "scripts/test_p2p_sustained_relay_receipts.py": (
        "same-host multi-process harness executed transitively in "
        "ci.yml rust job via test_p2p_core_relay_e2ee.py; direct "
        "workflow step pending .github/workflows push permission, see "
        "docs/CI_WORKFLOW_WIRING_PENDING.md"
    ),
    "scripts/test_paper_demo.py": _VERIFY_ALL_REASON,
    "scripts/test_p2p_outbound_queue.py": (
        "real-process definitely-unsent recovery exercise verified passing "
        "locally 2026-12-23 and exercised by the verify_all.py engineering "
        "profile (outbound-recovery check); direct workflow step pending "
        ".github/workflows push permission"
    ),
    "scripts/test_p2p_soak_cleanup.py": (
        "real-process soak cleanup exercise exercised by the verify_all.py "
        "engineering profile (p2p-soak-cleanup check, after p2p-build); "
        "direct workflow step pending .github/workflows push permission"
    ),
    "scripts/test_gate_ghost_keyless_evidence.py": (
        "offline suite verified passing 2026-12-23 and exercised by the "
        "verify_all.py engineering profile (gate-ghost-keyless check); "
        "direct workflow step pending .github/workflows push permission, "
        "see docs/GATE_GHOST_KEYLESS.md"
    ),
    "scripts/test_refresh_exchange_calendar.py": (
        "CLI suite for the previously unwired "
        "refresh_exchange_calendar.py entrypoint, exercised by the "
        "verify_all.py engineering profile; direct workflow step "
        "pending .github/workflows push permission"
    ),
}

# Cargo manifests not built/tested by any workflow.
MANIFEST_ALLOWLIST = {
    "apps/angel-desktop/Cargo.toml": (
        "GUI desktop wrapper (eframe/x11/wayland); its committed "
        "Cargo.lock is inventoried, advisory-scanned and in the SBOM, "
        "but no gating workflow builds it yet: compile wiring is "
        "validated statically by "
        "scripts/check_rust_aux_compile_wiring.py (verify_all "
        "engineering profile) and the ready-to-apply ci.yml rust-aux "
        "job in docs/RUST_AUX_COMPILE_WIRING.md needs an owner "
        "workflow push (App has no workflows permission); remove this "
        "entry in that same change. Its bin source lives in "
        "services/p2p-node/src/angel_desktop.rs."
    ),
    "services/p2p-node/fuzz/Cargo.toml": (
        "libFuzzer harnesses (running them needs cargo-fuzz/nightly; "
        "not a completed fuzz campaign); decoder behaviour is "
        "exercised offline by scripts/test_run_p2p_wire_fuzz_smoke.py "
        "in ci.yml and its Cargo.lock is audited in "
        "dependency-security.yml. Compile wiring for all 6 targets is "
        "validated statically by "
        "scripts/check_rust_aux_compile_wiring.py (verify_all "
        "engineering profile); the gating cargo check step is in the "
        "owner-apply pack docs/RUST_AUX_COMPILE_WIRING.md, and this "
        "entry must be removed in that same change."
    ),
}

# Every test file in the tree, not only the directories that happen to hold
# tests today: a test merged anywhere else must not escape the ratchet.
TEST_GLOBS = (
    "**/test_*.py",
    "**/*_test.py",
    "**/test_*.mjs",
    "apps/web/src/**/*.test.ts",
    "apps/web/src/**/*.test.tsx",
)
_EXCLUDED_PARTS = {"target", "node_modules", ".git"}

TEST_PATH = re.compile(
    r"(?<![A-Za-z0-9_./-])((?:[A-Za-z0-9_.-]+/)*"
    r"(?:test_[A-Za-z0-9_]+\.(?:py|mjs)|[A-Za-z0-9_]+_test\.py))"
)
HEREDOC = re.compile(r"<<(-)?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
# pytest options whose value is not a target (an --ignore/--deselect
# value names a test precisely so it does NOT run).
PYTEST_VALUE_OPTIONS = {
    "--ignore", "--ignore-glob", "--deselect", "-k", "-m", "-p", "-o",
    "--override-ini", "-c", "--confcutdir", "--rootdir", "--junitxml",
    "--basetemp", "--cache-clear", "-W", "--maxfail", "--durations",
    "--tb", "--color", "-r", "--log-level",
}
SHELL_KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "time"}
WRAPPER_COMMANDS = {"sudo", "env", "setsid", "nice", "stdbuf", "timeout", "command", "exec"}
DISCOVER = re.compile(
    r"unittest\s+discover\s+-s\s+(\S+)\s+-p\s+['\"]([^'\"]+)['\"]"
)
MANIFEST_PATH = re.compile(
    r"\bcargo\s+(?:test|build|check|clippy|run|bench)\b[^\n]*--manifest-path[= ]\s*(\S+)"
)
QUOTED_NAME = re.compile(r"['\"]([a-z][a-z0-9_]*)['\"]")
TUPLE_NAMES = re.compile(r"\b(?:required|pending)\s*=\s*\((.*?)\)", re.DOTALL)
EXECUTION = re.compile(
    r"(?:^|[\s;&|(])(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
    r"(?:sudo\s+(?:-\S+\s+)*)?(?:env\s+(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*)?"
    r"(?:\S*/)?(?:python3?|pytest|unittest|cargo|bash|sh|npm|node)\b"
)
MASKED = re.compile(r"\|\|\s*(?:true|:|echo\b|exit\s+0\b)|;\s*true\s*$")
NON_EXECUTING = re.compile(r"^\s*(?:echo|printf|cat|grep|ls|test\s+-[fe]|\[)\b")
DEAD_PREFIX = re.compile(r"^\s*(?:false\s*&&|true\s*\|\|)")
GATING_TRIGGERS = {"push", "pull_request"}


class _UniqueKeyLoader(yaml.SafeLoader):
    """Reject duplicate mapping keys instead of silently dropping a gate."""


def _unique_mapping(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "workflow mapping", node.start_mark,
                f"duplicate key: {key}", key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping
)


def _is_literal_false(value) -> bool:
    if value is False:
        return True
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("false", "${{ false }}", "${{false}}"):
            return True
        # An expression that is false by construction never gates, even
        # though it is not the literal `false`.
        inner = text.removeprefix("${{").removesuffix("}}").strip()
        return bool(re.match(r"^(false\s*&&|!\s*true\b)", inner)
                    or re.search(r"&&\s*false$", inner))
    return False


def _is_truthy(value) -> bool:
    if value is True:
        return True
    if not isinstance(value, str):
        return False
    text = value.strip().lower()
    if text in ("true", "${{ true }}", "${{true}}"):
        return True
    # continue-on-error: ${{ true || <anything> }} masks every failure.
    inner = text.removeprefix("${{").removesuffix("}}").strip()
    return bool(re.match(r"^true\s*\|\|", inner)
                or re.search(r"\|\|\s*true$", inner))


def _triggers(data: dict) -> set[str]:
    # YAML 1.1 parses the bare key ``on`` as boolean True.
    on = data.get("on", data.get(True))
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return {item for item in on if isinstance(item, str)}
    if isinstance(on, dict):
        return {key for key in on if isinstance(key, str)}
    return set()


def run_commands(root: Path) -> dict[str, list[str]]:
    """Map workflow filename -> gating run: command strings.

    Only workflows triggered by push/pull_request, only real job steps, and
    only jobs/steps that are not disabled or failure-masked contribute.
    Raises ValueError on unparseable or structurally invalid workflows so a
    broken workflow can never be read as covering (or not needing) tests.
    """
    workflows = root / ".github" / "workflows"
    commands: dict[str, list[str]] = {}
    for path in sorted(workflows.glob("*.yml")) + sorted(workflows.glob("*.yaml")):
        try:
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
        except yaml.YAMLError as error:
            raise ValueError(f"{path.name}: invalid workflow YAML: {error}") from error
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
            raise ValueError(f"{path.name}: workflow must define a jobs mapping")
        if not (_triggers(data) & GATING_TRIGGERS):
            continue  # manual/scheduled runs never gate a merge
        found: list[str] = []
        for job_name, job in data["jobs"].items():
            if not isinstance(job, dict):
                raise ValueError(f"{path.name}: invalid job {job_name}")
            if _is_literal_false(job.get("if")) or _is_truthy(job.get("continue-on-error")):
                continue
            steps = job.get("steps", [])
            if not isinstance(steps, list):
                raise ValueError(f"{path.name}: job {job_name} steps must be a list")
            for step in steps:
                if not isinstance(step, dict) or "run" not in step:
                    continue
                if _is_literal_false(step.get("if")) or _is_truthy(step.get("continue-on-error")):
                    continue
                if not isinstance(step["run"], str):
                    raise ValueError(f"{path.name}: job {job_name} run must be text")
                found.append(step["run"])
        commands[path.name] = found
    return commands


def _logical_lines(run: str) -> list[str]:
    """Executable logical shell lines of a run block.

    Joins backslash continuations, drops comments, and drops lines whose
    failure cannot fail the step (masked exit status, ``set +e`` regions,
    ``if false`` blocks) or that cannot execute anything (echo/cat/...).
    """
    joined: list[str] = []
    pending = ""
    for raw in run.splitlines():
        line = raw.rstrip()
        if line.endswith("\\") and not line.endswith("\\\\"):
            pending += line[:-1] + " "
            continue
        joined.append(pending + line)
        pending = ""
    if pending:
        joined.append(pending)

    lines: list[str] = []
    errexit_off = False
    dead_depth = 0
    heredocs: list[str] = []
    for line in joined:
        if heredocs:
            # Heredoc body is data fed to a command, not commands: a
            # test named (or even "run") inside it never executes.
            if line.strip() == heredocs[0]:
                heredocs.pop(0)
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "<<<" not in line:
            heredocs = [m.group(2) for m in HEREDOC.finditer(line)]
        # A trailing comment mentioning a test is not an execution of it.
        line = re.sub(r"\s+#.*$", "", line)
        stripped = line.strip()
        if re.match(r"set\s+\+e\b", stripped):
            errexit_off = True
            continue
        if re.match(r"set\s+-[a-z]*e", stripped):
            errexit_off = False
            continue
        if dead_depth:
            if re.match(r"if\b", stripped):
                dead_depth += 1
            elif re.match(r"fi\b", stripped):
                dead_depth -= 1
            continue
        if re.match(r"if\s+(?:false|!\s*true)\b", stripped):
            if not re.search(r"\bfi\b", stripped):
                dead_depth = 1
            continue
        if errexit_off or MASKED.search(line) or DEAD_PREFIX.match(line):
            continue
        if re.search(r"(?<![&>])\s&(?![&>])(\s|$)", line):
            continue  # backgrounded: exit status never gates the step
        if NON_EXECUTING.match(line) or "py_compile" in line:
            continue  # mention / syntax check only, not execution
        lines.append(line)
    return lines


def _all_tests(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for pattern in TEST_GLOBS
        for path in root.glob(pattern)
        if not (_EXCLUDED_PARTS & set(path.relative_to(root).parts))
        and path.is_file()
    }


def _segments(line: str) -> list[str]:
    """Shell segments of a logical line, split on ; && || and pipes."""
    return [seg for seg in re.split(r"&&|\|\||[;|]", line) if seg.strip()]


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _command_tokens(segment: str) -> list[str]:
    """Tokens starting at the executed program of a shell segment.

    Strips leading keywords (``if``/``while``/``!``/``time``), env
    assignments and wrapper commands (``sudo``/``env``/``timeout 60``/
    ``setsid`` ...). A segment that merely mentions a program later --
    an argument, a function definition, a ``for`` list -- yields that
    first word instead, so it cannot claim coverage.
    """
    tokens = _tokens(segment.strip().lstrip("({"))
    while tokens:
        head = tokens[0].lstrip("$(").lstrip("(")
        if head in SHELL_KEYWORDS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", head):
            tokens = tokens[1:]
            continue
        base = Path(head).name
        if base in WRAPPER_COMMANDS:
            tokens = tokens[1:]
            # Skip wrapper flags and, for timeout, its duration operand.
            while tokens and tokens[0].startswith("-"):
                tokens = tokens[1:]
            if base == "timeout" and tokens and re.match(
                r"^[0-9]+(\.[0-9]+)?[smhd]?$", tokens[0]
            ):
                tokens = tokens[1:]
            continue
        tokens[0] = head
        return tokens
    return tokens


def _resolve_target(target: str, all_tests: set[str],
                    by_name: dict[str, list[str]]) -> str | None:
    """Map an executed target to a test file, or None.

    Path-qualified targets cover exactly that file, never a same-named
    test elsewhere; a bare basename covers only when unique. A dotted
    module name (``scripts.test_alpha``) maps to its file.
    """
    target = target.strip("'\"").split("::")[0].removeprefix("./")
    if target in all_tests:
        return target
    if "/" not in target:
        if len(by_name.get(target, [])) == 1:
            return by_name[target][0]
        module_path = target.replace(".", "/") + ".py"
        if module_path in all_tests:
            return module_path
        if len(by_name.get(target + ".py", [])) == 1:
            return by_name[target + ".py"][0]
    return None


def _pytest_targets(args: list[str]) -> tuple[list[str], list[str]] | None:
    """(positional targets, --ignore/--deselect values), or None if the
    run only collects test names and executes nothing."""
    if any(arg in ("--collect-only", "--co") for arg in args):
        return None
    targets: list[str] = []
    excluded: list[str] = []
    pending_option = ""
    for arg in args:
        if pending_option:
            if pending_option in ("--ignore", "--deselect"):
                excluded.append(arg)
            pending_option = ""
            continue
        if arg in PYTEST_VALUE_OPTIONS:
            pending_option = arg
            continue
        matched = [opt for opt in PYTEST_VALUE_OPTIONS
                   if arg.startswith(opt + "=")]
        if matched:
            if matched[0] in ("--ignore", "--deselect"):
                excluded.append(arg.split("=", 1)[1])
            continue
        if arg.startswith("-"):
            continue
        targets.append(arg)
    return targets, excluded


def _segment_coverage(root: Path, segment: str, all_tests: set[str],
                      by_name: dict[str, list[str]],
                      depth: int = 0) -> set[str]:
    """Tests one shell segment actually executes."""
    tokens = _command_tokens(segment)
    if not tokens:
        return set()
    program = Path(tokens[0]).name
    args = tokens[1:]
    covered: set[str] = set()

    def add(target: str) -> None:
        rel = _resolve_target(target, all_tests, by_name)
        if rel:
            covered.add(rel)

    if program in ("python", "python3") or re.match(r"^python3\.\d+$", program):
        index = 0
        while index < len(args) and args[index].startswith("-"):
            flag = args[index]
            if flag == "-c":
                return set()  # code string: mentions inside never parse
            if flag == "-m":
                if index + 1 >= len(args):
                    return set()
                module, rest = args[index + 1], args[index + 2:]
                if module == "pytest":
                    return _pytest_coverage(rest, all_tests, by_name)
                if module == "unittest":
                    return _unittest_coverage(segment, rest, all_tests, by_name)
                add(module)
                return covered
            index += 2 if flag in ("-W", "-X", "--check-hash-based-pycs") else 1
        if index < len(args):
            add(args[index])  # only the executed script, not its arguments
        return covered
    if program == "pytest":
        return _pytest_coverage(args, all_tests, by_name)
    if program == "unittest":
        return _unittest_coverage(segment, args, all_tests, by_name)
    if program == "node":
        for arg in args:
            if not arg.startswith("-"):
                add(arg)
                break
        return covered
    if program in ("bash", "sh") and depth == 0:
        # One level of shell-wrapper indirection: a gating step running
        # `bash scripts/run_x.sh` exercises the tests that wrapper
        # itself executes (e.g. node scripts/test_platform20_browser.mjs).
        for arg in args:
            if arg.startswith("-"):
                continue
            wrapper = root / arg.removeprefix("./")
            if wrapper.suffix == ".sh" and wrapper.is_file():
                for line in _logical_lines(
                    wrapper.read_text(encoding="utf-8", errors="ignore")
                ):
                    for inner in _segments(line):
                        covered |= _segment_coverage(
                            root, inner, all_tests, by_name, depth=1)
            break
        return covered
    if program == "npm" and re.match(r"^(run\s+)?test\b", " ".join(args)):
        return {rel for rel in all_tests if rel.startswith("apps/web/")}
    return covered


def _pytest_coverage(args: list[str], all_tests: set[str],
                     by_name: dict[str, list[str]]) -> set[str]:
    # A -k/-m selection runs only a subset of what the target collects;
    # which tests survive is not statically the whole target, so it
    # cannot claim coverage for the target.
    if any(arg in ("-k", "-m", "--keyword", "--markers")
           or arg.startswith(("-k=", "-m=", "--keyword=", "--markers="))
           or re.match(r"^-[km]\S", arg) for arg in args):
        return set()
    parsed = _pytest_targets(args)
    if parsed is None:
        return set()
    targets, excluded = parsed
    covered: set[str] = set()
    for target in targets:
        rel = _resolve_target(target, all_tests, by_name)
        if rel:
            covered.add(rel)
            continue
        # A directory target collects recursively; a single file under
        # scripts/ must not cover all of scripts/ (handled above).
        directory = target.strip("'\"").rstrip("/").removeprefix("./")
        covered.update(
            rel for rel in all_tests
            if rel.startswith(directory + "/")
        )
    for value in excluded:
        # An ignored/deselected test does not run even when a directory
        # target would otherwise collect it.
        rel = _resolve_target(value, all_tests, by_name)
        if rel:
            covered.discard(rel)
        prefix = value.strip("'\"").rstrip("/").removeprefix("./") + "/"
        covered = {rel for rel in covered if not rel.startswith(prefix)}
    return covered


def _unittest_coverage(segment: str, args: list[str], all_tests: set[str],
                       by_name: dict[str, list[str]]) -> set[str]:
    if any(arg == "-k" or re.match(r"^-k\S", arg) for arg in args):
        return set()  # -k selects a subset; not whole-target coverage
    covered: set[str] = set()
    for directory, pattern in DISCOVER.findall(segment):
        for rel in all_tests:
            if Path(rel).parent.as_posix() == directory and fnmatch.fnmatchcase(
                Path(rel).name, pattern
            ):
                covered.add(rel)
    if covered:
        return covered
    for arg in args:
        if arg.startswith("-"):
            continue
        rel = _resolve_target(arg, all_tests, by_name)
        if rel:
            covered.add(rel)
    return covered


def covered_tests(root: Path, commands: dict[str, list[str]]) -> set[str]:
    covered: set[str] = set()
    all_tests = _all_tests(root)
    by_name: dict[str, list[str]] = {}
    for rel in all_tests:
        by_name.setdefault(Path(rel).name, []).append(rel)

    for workflow, runs in commands.items():
        for run in runs:
            for line in _logical_lines(run):
                if not EXECUTION.search(line):
                    continue
                for segment in _segments(line):
                    covered |= _segment_coverage(
                        root, segment, all_tests, by_name)
            if workflow == "new-platform-modules-tests.yml":
                # Required/pending tuples name modules; the workflow runs
                # scripts/test_<name>.py for each and fails if it is absent.
                # Only names inside those tuples count, not any quoted word.
                for tuple_body in TUPLE_NAMES.findall(run):
                    for name in QUOTED_NAME.findall(tuple_body):
                        rel = f"scripts/test_{name}.py"
                        if rel in all_tests:
                            covered.add(rel)
    return covered


def covered_manifests(commands: dict[str, list[str]]) -> set[str]:
    covered: set[str] = set()
    for runs in commands.values():
        for run in runs:
            for line in _logical_lines(run):
                covered.update(
                    match.strip("'\"") for match in MANIFEST_PATH.findall(line)
                )
    return covered


def check(root: Path) -> list[str]:
    root = Path(root)
    if not (root / ".github" / "workflows").is_dir():
        return ["no .github/workflows directory found"]
    try:
        commands = run_commands(root)
    except (OSError, ValueError) as error:
        return [str(error)]
    if not commands:
        return ["no gating (push/pull_request) workflow YAML files found"]
    errors: list[str] = []

    all_tests = _all_tests(root)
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
        if not (_EXCLUDED_PARTS & set(path.relative_to(root).parts))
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
