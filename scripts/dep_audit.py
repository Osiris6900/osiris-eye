#!/usr/bin/env python3
"""Dependency audit (spec path): run the existing dependency checkers.

Thin orchestration over checkers that already exist -- this script adds
no new policy and claims no scan it did not run:

Offline (default, no network):
  - ``scripts/check_dependency_inventory.py`` -- every lockfile present,
    inventoried, integrity-pinned;
  - ``scripts/check_python_lock.py`` -- hashed Python deployment lock
    matches ``pyproject.toml``;
  - ``scripts/check_p2p_known_vulnerable_locks.py`` -- known-vulnerable
    version ratchet over every Cargo.lock.

Optional OSV advisory scan (network, explicit opt-in only):
  - ``--osv-report PATH`` validates a retained report offline via
    ``scan_dependency_advisories.py --check``;
  - ``--osv-scan --source-commit SHA --output PATH`` runs the real OSV
    scan via ``scan_dependency_advisories.py``.

Without an OSV flag this is an inventory/ratchet audit, *not* a
vulnerability scan, and the JSON summary says so. Exit code is non-zero
if any checker fails.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(name: str, argv: list[str]) -> dict:
    proc = subprocess.run(
        [sys.executable, *argv], cwd=ROOT, capture_output=True,
        text=True, timeout=600)
    return {
        "checker": name,
        "command": " ".join(argv),
        "exit_code": proc.returncode,
        "passed": proc.returncode == 0,
        "stdout_tail": proc.stdout.strip().splitlines()[-5:],
        "stderr_tail": proc.stderr.strip().splitlines()[-5:],
    }


def run_audit(*, osv_report: str | None = None, osv_scan: bool = False,
              source_commit: str | None = None,
              output: str | None = None, runner=_run) -> dict:
    """Run the checkers and return the summary dict (no printing)."""
    checks = [
        runner("check_dependency_inventory",
               ["scripts/check_dependency_inventory.py", "--root", "."]),
        runner("check_python_lock", ["scripts/check_python_lock.py"]),
        runner("check_p2p_known_vulnerable_locks",
               ["scripts/check_p2p_known_vulnerable_locks.py",
                "services/p2p-node/Cargo.lock"]),
    ]
    osv_mode = "not_run"
    if osv_report:
        osv_mode = "retained_report_check"
        checks.append(runner(
            "scan_dependency_advisories",
            ["scripts/scan_dependency_advisories.py",
             "--check", osv_report]))
    elif osv_scan:
        if not source_commit or not output:
            raise ValueError("osv_scan_requires_source_commit_and_output")
        osv_mode = "live_osv_scan"
        checks.append(runner(
            "scan_dependency_advisories",
            ["scripts/scan_dependency_advisories.py",
             "--source-commit", source_commit, "--output", output,
             "--fail-on-vulnerability"]))
    return {
        "audit": "dep_audit",
        "checks": checks,
        "passed": all(check["passed"] for check in checks),
        "osv": osv_mode,
        "vulnerability_scan_claimed": osv_mode != "not_run",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--osv-report",
                        help="validate a retained OSV report offline")
    parser.add_argument("--osv-scan", action="store_true",
                        help="run the live OSV advisory scan (network)")
    parser.add_argument("--source-commit",
                        help="full Git SHA whose locks are scanned")
    parser.add_argument("--output", help="OSV report output path")
    args = parser.parse_args(argv)
    if args.osv_report and args.osv_scan:
        parser.error("--osv-report and --osv-scan are mutually exclusive")
    try:
        summary = run_audit(osv_report=args.osv_report,
                            osv_scan=args.osv_scan,
                            source_commit=args.source_commit,
                            output=args.output)
    except ValueError as exc:
        print(json.dumps({"audit": "dep_audit", "error": str(exc)}))
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
