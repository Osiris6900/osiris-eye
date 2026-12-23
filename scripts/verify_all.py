#!/usr/bin/env python3
"""One-command fail-closed verification for Osiris Eye.

The default is a dry run. Pass --execute to run the checks. This does not
upgrade dependencies, download artifacts, submit broker orders, commit, or merge.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKS = [
    ("python-tests", ["python", "-m", "pytest", "-q", "services/quant-api/tests", "--junitxml", "@artifacts@/python-tests.xml"], None),
    ("release-evidence-contracts", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_release*.py"], None),
    ("release-inventory", ["python", "scripts/check_release_gate_status.py"], None),
    ("release-strict", ["python", "scripts/check_release_gate_status.py", "--strict"], None),
    ("p2p-workflows", ["python", "scripts/check_p2p_workflows.py"], None),
    ("rust-risk", ["cargo", "test", "--locked", "--manifest-path", "crates/risk-kernel/Cargo.toml"], None),
    ("rust-p2p", ["cargo", "test", "--locked", "--manifest-path", "services/p2p-node/Cargo.toml", "--all-targets"], None),
    ("frontend-typecheck", ["npm", "run", "typecheck"], "apps/web"),
    ("frontend-tests", ["npm", "test", "--", "--run"], "apps/web"),
    ("frontend-build", ["npm", "run", "build"], "apps/web"),
]

# This profile exercises local implementations. It never substitutes for the
# default strict release profile, vendor rights or independent-host acceptance.
ENGINEERING_CHECKS = [
    # Self-enforcing disposition ratchet: verify_all must fail locally, not
    # only in CI, if a test suite is neither workflow-covered, pending with
    # a verify_all disposition, nor explicitly excluded below.
    ("ci-test-coverage", ["python", "scripts/check_ci_test_coverage.py"], None),
    ("ci-coverage-contracts", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_ci_test_coverage.py"], None),
    ("verify-all-planner", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_verify_all.py"], None),
    # CI-parity: every offline checker ci.yml gates on (and the checker
    # suites ci.yml runs directly) must also run here, so a local
    # engineering green cannot hide a CI-only checker failure.
    # test_verify_all.py ratchets the ci.yml checker half of this.
    ("secret-scan", ["python", "scripts/scan_committed_secrets.py"], None),
    ("secret-scan-contracts", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_scan_committed_secrets.py"], None),
    ("action-pinning", ["python", "scripts/check_action_pinning.py"], None),
    ("action-pinning-contracts", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_action_pinning.py"], None),
    ("workflow-guardrails", ["python", "scripts/check_workflow_guardrails.py"], None),
    ("workflow-guardrails-contracts", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_workflow_guardrails.py"], None),
    ("reviewer-scope-pack", ["python", "scripts/check_reviewer_scope_pack.py"], None),
    ("reviewer-scope-pack-contracts", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_reviewer_scope_pack.py"], None),
    ("admin-prototype", ["python", "scripts/check_admin_prototype.py"], None),
    ("admin-prototype-contracts", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_admin_prototype.py"], None),
    ("integration-ci-targets", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_integration_ci_targets.py"], None),
    ("ghost-keyless-consistency", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_ghost_keyless_consistency.py"], None),
    ("integrated-paper-release", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_integrated_paper_release.py"], None),
    ("market-data-contract", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_market_data_contract.py"], None),
    ("master-integration", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_master_integration.py"], None),
    ("operator-permissions", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_operator_permissions.py"], None),
    ("staging-config", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_staging_config.py"], None),
    ("release-inventory", ["python", "scripts/check_release_gate_status.py"], None),
    ("release-evidence-contracts", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_release*.py"], None),
    ("dependency-advisories", ["python", "scripts/scan_dependency_advisories.py", "--check", "docs/P2P_DEPENDENCY_ADVISORIES.json", "--fail-on-vulnerability"], None),
    ("python-lock", ["python", "scripts/check_python_lock.py"], None),
    ("license-provenance", ["python", "scripts/check_license_provenance.py"], None),
    ("supply-chain-sbom", ["python", "scripts/generate_dependency_sbom.py", "--offline", "--crate-cache", "docs/CRATE_LICENSE_PROVENANCE.json", "--output", "@artifacts@/dependency-sbom.json", "--provenance-output", "@artifacts@/dependency-sbom-provenance.json"], None),
    ("p2p-workflows", ["python", "scripts/check_p2p_workflows.py"], None),
    ("rust-risk", ["cargo", "test", "--locked", "--manifest-path", "crates/risk-kernel/Cargo.toml"], None),
    ("rust-p2p", ["cargo", "test", "--locked", "--manifest-path", "services/p2p-node/Cargo.toml", "--all-targets"], None),
    ("rust-native", ["cargo", "test", "--locked", "--manifest-path", "crates/native-feed/Cargo.toml"], None),
    # Static (offline) compile-wiring validation for the two manifests no
    # gating workflow builds yet (angel-desktop GUI, p2p-node fuzz
    # harnesses). The actual cargo check runs via the script's --execute
    # mode and the owner-apply ci.yml rust-aux job; see
    # docs/RUST_AUX_COMPILE_WIRING.md. Static here so the engineering
    # profile needs no GUI libraries, clang or nightly toolchain.
    ("rust-aux-compile-wiring", ["python", "scripts/check_rust_aux_compile_wiring.py"], None),
    ("native-build", ["cargo", "build", "--locked", "--manifest-path", "crates/native-feed/Cargo.toml"], None),
    ("p2p-build", ["cargo", "build", "--locked", "--manifest-path", "services/p2p-node/Cargo.toml", "--bins"], None),
    ("p2p-soak-cleanup", ["python", "scripts/test_p2p_soak_cleanup.py"], None),
    ("python-tests", ["python", "-m", "pytest", "-q", "services/quant-api/tests", "tests/test_ultra_fast_feed.py", "--junitxml", "@artifacts@/python-tests.xml"], None),
    ("native-process", ["python", "scripts/test_native_feed_process.py"], None),
    ("peer-receipts", ["python", "scripts/test_p2p_delivery_receipts.py"], None),
    ("outbound-recovery", ["python", "scripts/test_p2p_outbound_queue.py"], None),
    ("receipt-paper", ["python", "scripts/run_receipt_paper_acceptance.py", "--output", "@artifacts@/receipt-paper/receipt-paper.json"], None),
    ("receipt-artifact-integrity", ["python", "scripts/verify_receipt_paper_artifact.py", "--artifact-dir", "@artifacts@/receipt-paper", "--commit", "@commit@"], None),
    ("market-paper", ["python", "scripts/run_market_paper_acceptance.py", "--output", "@artifacts@/market-paper.json"], None),
    ("local-paper-dr", ["python", "scripts/run_paper_dr_exercise.py", "--output-dir", "@artifacts@/paper-dr"], None),
    ("local-paper-service-dr", ["python", "scripts/run_paper_service_dr_exercise.py", "--output-dir", "@artifacts@/paper-service-dr"], None),
    ("local-dr-integrity", ["python", "scripts/verify_paper_dr_artifacts.py", "@artifacts@/paper-dr"], None),
    ("local-service-dr-integrity", ["python", "scripts/verify_paper_service_dr_artifacts.py", "@artifacts@/paper-service-dr", "--commit", "@commit@"], None),
    ("portable-recovery", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_paper_cross_runner_restore.py"], None),
    ("paper-failures", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_run_paper_failure_exercise.py"], None),
    ("model-archive", ["python", "scripts/record_model_research_evidence.py", "--output-dir", "@artifacts@/model-research", "--commit-sha", "@commit@"], None),
    ("recovery-intakes", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_verify_cross_runner_dr_artifacts.py"], None),
    ("security-intake", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_external_crypto_review_intake.py"], None),
    ("vendor-intake", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_vendor_entitlement_evidence.py"], None),
    ("issue-close-readiness", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_issue_close_readiness.py"], None),
    ("network-bootstrap", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_network_bootstrap.py"], None),
    ("gate-ghost-keyless", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_gate_ghost_keyless_evidence.py"], None),
    # Offline suites registered in check_ci_test_coverage.PENDING_WORKFLOW_WIRING:
    # direct ci.yml steps still need an owner workflow push, so the engineering
    # profile exercises them here instead of leaving them unwired everywhere.
    ("second-host-matrix-evidence", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_second_host_matrix_evidence.py"], None),
    ("second-host-evidence", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_check_second_host_evidence.py"], None),
    ("host-auto-evidence", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_host_auto_evidence.py"], None),
    ("encrypted-backup-dr", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_encrypted_backup_dr.py"], None),
    ("release-sbom-generator", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_generate_release_sbom.py"], None),
    ("reproducible-release-build", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_reproducible_release_build.py"], None),
    ("token-rotation", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_token_rotation.py"], None),
    ("master-integration-preflight", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_master_integration_preflight.py"], None),
    ("paper-service-dr-verifier", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_verify_paper_service_dr_artifacts.py"], None),
    ("paper-demo", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_paper_demo.py"], None),
    ("exchange-calendar-refresh", ["python", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_refresh_exchange_calendar.py"], None),
    ("frontend-typecheck", ["npm", "run", "typecheck"], "apps/web"),
    ("frontend-tests", ["npm", "test"], "apps/web"),
    ("frontend-build", ["npm", "run", "build"], "apps/web"),
    ("browser", ["bash", "scripts/run_platform20_browser.sh"], None),
]
# PENDING_WORKFLOW_WIRING suites deliberately NOT engineering checks, with
# the reason. test_verify_all.py ratchets this: every pending suite must be
# either an ENGINEERING_CHECKS command above or named here, so a newly
# pending suite cannot silently stay unwired in both CI and verify_all.
PENDING_SUITE_EXCLUSIONS = {
    "scripts/test_p2p_sustained_relay_receipts.py": (
        "needs release core+relay binaries; already gates CI transitively "
        "via test_p2p_core_relay_e2ee.py in the ci.yml rust job, and the "
        "engineering profile builds debug binaries only"
    ),
}
# TEST_ALLOWLIST suites (check_ci_test_coverage) that genuinely cannot run
# in verify_all either: each needs genuinely independent SSH hosts, which a
# single-host verification must never fake. Named here so every non-CI
# suite has exactly one disposition; test_verify_all.py ratchets this too.
ALLOWLISTED_SUITE_EXCLUSIONS = {
    "scripts/test_p2p_cross_host_ssh.py": (
        "requires a second SSH-reachable host with the release binary; "
        "syntax-checked in ci.yml only"
    ),
    "scripts/test_p2p_cross_host_e2ee_ssh.py": (
        "requires two SSH-reachable hosts; manual-dispatch workflow only, "
        "cannot gate a merge or a local verify_all run"
    ),
    "scripts/test_p2p_three_host_e2ee_ssh.py": (
        "requires three SSH-reachable hosts; manual-dispatch workflow "
        "only, cannot gate a merge or a local verify_all run"
    ),
}
# Shrink-only ceilings, enforced by test_verify_all.py (which the
# engineering profile now runs as verify-all-planner). Lower a ceiling in
# the same change that wires a suite directly into a workflow or into
# ENGINEERING_CHECKS; never raise one to register a new pending/excluded
# suite -- wire the new suite into a gating workflow step (or an existing
# discover/pytest selection) instead. Counts at introduction, 2026-12-23:
# 17 PENDING_WORKFLOW_WIRING (16 verify_all-wired + 1 excluded above) and
# 3 TEST_ALLOWLIST (all excluded above).
PENDING_WORKFLOW_WIRING_CEILING = 17
PENDING_SUITE_EXCLUSIONS_CEILING = 1
ALLOWLISTED_SUITE_EXCLUSIONS_CEILING = 3
WORKSTREAM_CHECKS = {
    "W01": ["python-tests", "vendor-intake"], "W02": ["python-tests", "rust-risk", "market-paper", "receipt-paper"],
    "W03": ["python-tests", "frontend-tests", "frontend-build", "browser"],
    "W04": ["python-tests", "frontend-tests", "browser"], "W05": ["python-tests", "security-intake"],
    "W06": ["python-tests", "recovery-intakes"], "W07": ["python-tests"],
    "W08": ["rust-p2p", "peer-receipts", "outbound-recovery", "receipt-paper", "python-tests"], "W09": ["python-tests"],
    "W10": ["python-tests"], "W11": ["python-tests"], "W12": ["python-tests"],
    "W13": ["python-tests", "market-paper", "paper-failures"], "W14": ["python-tests", "browser"],
    "W15": ["python-tests", "browser"], "W16": ["python-tests", "market-paper", "receipt-paper"],
    "W17": ["python-tests"], "W18": ["python-tests", "recovery-intakes", "local-paper-dr", "local-paper-service-dr", "local-dr-integrity", "local-service-dr-integrity", "portable-recovery"],
    "W19": ["python-tests", "security-intake"], "W20": ["rust-native", "native-process", "python-tests"],
}

# These checks exercise implementations; inventory acceptance is a separate
# historical record and must never be inferred from a green local check.
RELEASE_GATE_CHECKS = {
    "T01": ["release-inventory", "dependency-advisories", "python-lock", "license-provenance", "p2p-workflows", "supply-chain-sbom"],
    "T02": ["p2p-workflows"], "T03": ["rust-p2p", "peer-receipts"],
    "T04": ["rust-p2p", "peer-receipts", "outbound-recovery"], "T05": ["rust-p2p"],
    "T06": ["security-intake"], "T07": ["python-tests", "vendor-intake"],
    "T08": ["python-tests"], "T09": ["vendor-intake"], "T10": ["python-tests"],
    "T11": ["python-tests", "model-archive"], "T12": ["python-tests", "model-archive"],
    "T13": ["python-tests", "rust-risk", "receipt-paper", "receipt-artifact-integrity"],
    "T14": ["python-tests", "market-paper", "receipt-paper", "receipt-artifact-integrity"],
    "T15": ["python-tests", "market-paper", "receipt-paper", "receipt-artifact-integrity"],
    "T16": ["python-tests", "paper-failures", "receipt-paper", "receipt-artifact-integrity"],
    "T17": ["browser", "peer-receipts", "python-tests"],
    "T18": ["local-paper-dr", "local-paper-service-dr", "local-dr-integrity", "local-service-dr-integrity", "portable-recovery", "recovery-intakes"],
    "T19": ["receipt-paper", "receipt-artifact-integrity", "market-paper", "peer-receipts", "outbound-recovery", "paper-failures"],
    "T20": ["release-inventory", "release-evidence-contracts", "security-intake", "vendor-intake"],
}


_REPO_PATH_PREFIXES = ("scripts/", "crates/", "services/", "apps/", "docs/", "tests/")


def validate_plan(checks, engineering=False):
    """Planner errors that must fail before any check runs.

    A renamed script, a duplicate check name (which would silently
    collapse in the report's by-name map), a missing cwd, or a
    workstream/gate reference to a check that no longer exists must
    fail the dry run too -- not surface only after a long --execute,
    and never as a green plan.
    """
    errors = []
    names = [name for name, _command, _cwd in checks]
    for name in sorted({n for n in names if names.count(n) > 1}):
        errors.append(f"duplicate check name: {name}")
    for name, command, cwd in checks:
        if not command:
            errors.append(f"{name}: empty command")
        if cwd and not (ROOT / cwd).is_dir():
            errors.append(f"{name}: cwd does not exist: {cwd}")
        for part in command:
            if "@" in part or not part.startswith(_REPO_PATH_PREFIXES):
                continue
            if not (ROOT / part).exists():
                errors.append(f"{name}: referenced path does not exist: {part}")
    if engineering:
        known = set(names)
        for label, mapping in (("workstream", WORKSTREAM_CHECKS),
                               ("release gate", RELEASE_GATE_CHECKS)):
            for owner, refs in mapping.items():
                for ref in refs:
                    if ref not in known:
                        errors.append(
                            f"{label} {owner} references unknown check: {ref}")
        try:
            inventory = json.loads(
                (ROOT / "docs/release-gate-status.json").read_text())
            gate_ids = [row["id"] for row in inventory["items"]]
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append(f"release gate inventory unreadable: {error}")
        else:
            if sorted(gate_ids) != sorted(RELEASE_GATE_CHECKS):
                errors.append(
                    "release gate inventory ids do not match "
                    f"RELEASE_GATE_CHECKS: {sorted(gate_ids)}")
    return errors



def run_check(name, command, cwd, timeout, extra_env=None):
    executable = shutil.which(command[0])
    if executable is None:
        return {"name": name, "status": "blocked", "reason": "tool unavailable: " + command[0]}
    try:
        # Own session/process group: on timeout the whole tree (cargo,
        # npm and their children) is killed, not just the direct child
        # -- a surviving grandchild could keep writing artifacts or
        # holding ports after verify_all reports the check blocked.
        process = subprocess.Popen(
            command, cwd=ROOT / cwd if cwd else ROOT,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
            env=None if extra_env is None else {**os.environ, **extra_env})
    except OSError as exc:
        return {"name": name, "status": "blocked", "reason": str(exc)}
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
        process.communicate()
        return {"name": name, "status": "blocked",
                "reason": f"timed out after {timeout}s; process group killed"}
    return {"name": name, "status": "passed" if process.returncode == 0 else "failed",
            "exit_code": process.returncode,
            "output_tail": (stdout + "\n" + stderr)[-4000:]}


def require_complete_pytest(result, report_path):
    """Exit zero alone can hide skipped integration tests. Require actual cases."""
    if result["status"] != "passed":
        return result
    try:
        raw = report_path.read_bytes()
        root = ET.fromstring(raw)
        if root.tag not in {"testsuites", "testsuite"}:
            raise ValueError("unexpected JUnit report root")
        cases = list(root.iter("testcase"))
        if not cases:
            raise ValueError("JUnit report contains no tests")
        skipped = sum(case.find("skipped") is not None for case in cases)
        failures = sum(case.find("failure") is not None or case.find("error") is not None
                       for case in cases)
        result = {**result, "test_evidence": {
            "path": str(report_path), "sha256": hashlib.sha256(raw).hexdigest(),
            "test_cases": len(cases), "skipped": skipped, "failures": failures,
        }}
        if skipped or failures:
            raise ValueError(f"incomplete Python test evidence: {skipped} skipped, {failures} failed")
    except (OSError, ValueError, ET.ParseError) as error:
        return {**result, "status": "failed", "reason": str(error)}
    return result


def source_snapshot():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, timeout=10)
    names = git("ls-files", "-z", "--cached", "--others", "--exclude-standard").decode().split("\0")
    hashes = {}
    for name in sorted(set(names) - {""}):
        path = ROOT / name
        if path.is_file() and not path.is_symlink():
            value = hashlib.sha256()
            with path.open("rb") as file:
                for chunk in iter(lambda: file.read(1024 * 1024), b""):
                    value.update(chunk)
            hashes[name] = value.hexdigest()
    return {"git_head": git("rev-parse", "HEAD").decode().strip(),
            "git_tree": git("rev-parse", "HEAD^{tree}").decode().strip(),
            "dirty": bool(git("status", "--porcelain")), "files_sha256": hashes,
            "worktree_sha256": hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()}


def engineering_report(results, before, after):
    report = build_report(results)
    by_name = {item["name"]: item["status"] for item in results}
    workstreams = {name: {"checks": checks, "engineering_checks_passed": all(by_name.get(check) == "passed" for check in checks),
                         "independent_acceptance": "pending"} for name, checks in WORKSTREAM_CHECKS.items()}
    stable = before == after
    inventory = json.loads((ROOT / "docs/release-gate-status.json").read_text())
    # An inventory gate with no RELEASE_GATE_CHECKS mapping (or a
    # duplicated gate id) fails closed in the report instead of
    # crashing with KeyError or silently collapsing two gates.
    gate_ids = [row.get("id") for row in inventory["items"]]
    gates_well_formed = (
        len(gate_ids) == len(set(gate_ids))
        and set(gate_ids) == set(RELEASE_GATE_CHECKS)
    )
    release_gates = {
        row.get("id"): {
            "checks": RELEASE_GATE_CHECKS.get(row.get("id"), []),
            "local_checks_passed": bool(RELEASE_GATE_CHECKS.get(row.get("id")))
            and all(by_name.get(check) == "passed"
                    for check in RELEASE_GATE_CHECKS.get(row.get("id"), [])),
            "inventory_status": row.get("status"),
            "remaining_requirement": row.get("blocker"),
            "current_candidate_acceptance_inferred": False,
        } for row in inventory["items"]
    }
    engineering_names = [name for name, _, _ in ENGINEERING_CHECKS]
    inventory_complete = (
        gates_well_formed
        and len(engineering_names) == len(set(engineering_names))
        and len(results) == len(by_name)
        and set(by_name) == set(engineering_names)
        and len(results) == len(ENGINEERING_CHECKS)
    )
    report.update(profile="engineering", source=after, source_unchanged=stable, workstreams=workstreams,
                  check_inventory_complete=inventory_complete,
                  release_gates=release_gates,
                  remaining_release_gates=[row.get("id") for row in inventory["items"] if not row.get("acceptance_satisfied")],
                  all_passed=report["all_passed"] and stable and inventory_complete and all(row["engineering_checks_passed"] for row in workstreams.values()),
                  release_accepted=False, completion_scope="local_implementation_checks_only")
    return report


def build_report(results):
    """A local verification report never authorizes live trading or a merge."""
    return {
        "schema": "osiris.verification.v1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "live_trading_authorized": False,
        "merge_authorized": False,
        "checks": results,
        "all_passed": bool(results) and all(item["status"] == "passed" for item in results),
        "external_evidence_required": [
            "independent-host 100-peer soak", "cryptographic security audit",
            "deployment and recovery evidence", "GitHub CI and required reviews",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Show checks without executing")
    parser.add_argument("--execute", action="store_true", help="Run the checks. Omit to dry-run.")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--profile", choices=["release", "engineering"], default="release")
    parser.add_argument("--report", type=Path, help="Optional JSON report path")
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    if args.execute and args.dry_run:
        parser.error("pass only one of --execute and --dry-run")
    if args.report and args.report.exists():
        parser.error("report path exists; refusing overwrite")
    checks = CHECKS if args.profile == "release" else ENGINEERING_CHECKS
    plan_errors = validate_plan(checks, engineering=args.profile == "engineering")
    if plan_errors:
        parser.error("invalid verification plan: " + "; ".join(plan_errors))
    if not (ROOT / "crates/risk-kernel/Cargo.toml").is_file():
        parser.error("Run from an Osiris Eye checkout containing the risk kernel")
    if not (ROOT / "services/quant-api/tests").is_dir():
        parser.error("paper and API tests are missing")
    if not args.execute:
        for name, command, cwd in checks:
            print(f"PLAN {name}: {command} (cwd={cwd or '.'})")
        return 0

    before = source_snapshot() if args.profile == "engineering" else None
    artifacts = Path(tempfile.mkdtemp(prefix="osiris-verification-evidence-"))
    results = []
    for name, command, cwd in checks:
        print("RUN " + name, file=sys.stderr, flush=True)
        environment = None
        command = [part.replace("@artifacts@", str(artifacts)) for part in command]
        if args.profile == "engineering":
            command = [part.replace("@commit@", before["git_head"]) for part in command]
            if command[0] == "python":
                command[0] = sys.executable
            environment = {
                "OSIRIS_TEST_PYTHON": sys.executable,
                "OSIRIS_P2P_TEST_BINARY": str(ROOT / "services/p2p-node/target/debug/osiris-p2p-node"),
                "OSIRIS_NATIVE_TEST_BINARY": str(ROOT / "crates/native-feed/target/debug/osiris-native-feed"),
                "OSIRIS_BROWSER_ARTIFACTS": str(artifacts / "browser"),
            }
        result = run_check(name, command, cwd, args.timeout, environment)
        if name == "python-tests":
            result = require_complete_pytest(result, artifacts / "python-tests.xml")
        results.append(result)
    report = build_report(results) if before is None else engineering_report(results, before, source_snapshot())
    report["artifact_directory"] = str(artifacts)
    report["artifacts_sha256"] = {str(path.relative_to(artifacts)): hashlib.sha256(path.read_bytes()).hexdigest()
                                  for path in sorted(artifacts.rglob("*")) if path.is_file() and not path.is_symlink()}
    print(json.dumps(report, indent=2))
    if args.report:
        # abspath, not resolve(): resolve() would follow a symlink at
        # the report path and write through it, defeating O_EXCL.
        path = Path(os.path.abspath(args.report))
        if path.exists():
            parser.error("report path exists; refusing overwrite")
        path.parent.mkdir(parents=True, exist_ok=True)
        # O_EXCL: never follow a symlink planted at the report path or
        # overwrite a file created after the existence check above.
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            parser.error("report path exists; refusing overwrite")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(report, indent=2) + "\n")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
