#!/usr/bin/env python3
"""Status recorder for the P2P wire-decode fuzz harness.

The default invocation does not run a fuzzer and must not be cited as a
campaign. `--execute` attempts a short libFuzzer smoke and records the result.
A crash or a missing toolchain is a failure. A skipped default run is honest
scaffolding, not acceptance evidence.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

TARGETS = (
    "decode_key_binding_handshake",
    "decode_encrypted_envelope",
    "decode_delivery_receipt",
    "decode_revocation_sync",
    "decode_observation",
)
ROOT = Path(__file__).resolve().parents[1]
FUZZ_MANIFEST = ROOT / "services" / "p2p-node" / "fuzz" / "Cargo.toml"


def status(*, executed: bool, reason: str, runs: list[dict] | None = None) -> dict:
    return {
        "schema": "osiris.p2p.wire-fuzz-smoke.v1",
        "evidence_class": "process_level_harness" if executed else "harness_not_executed",
        "executed": executed,
        "fuzz_campaign_complete": False,
        "independent_audit": False,
        "live_trading_authorized": False,
        "reason": reason,
        "targets": list(TARGETS),
        "runs": runs or [],
    }


def execute(seconds: int) -> dict:
    if seconds < 1 or seconds > 120:
        raise SystemExit("seconds must be from 1 to 120; this script is a smoke, not a campaign")
    cargo = shutil.which("cargo")
    if cargo is None:
        raise SystemExit("cargo is not on PATH; fuzz smoke was not executed")
    runs = []
    for target in TARGETS:
        command = [
            cargo, "fuzz", "run", "--manifest-path", str(FUZZ_MANIFEST),
            target, "--", f"-max_total_time={seconds}",
        ]
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
        runs.append({
            "target": target,
            "exit_code": completed.returncode,
            "stdout_tail": completed.stdout[-2000:],
            "stderr_tail": completed.stderr[-2000:],
        })
        if completed.returncode != 0:
            report = status(
                executed=True,
                reason="fuzz target failed or the toolchain could not run cargo-fuzz",
                runs=runs,
            )
            json.dump(report, sys.stdout, indent=2)
            sys.stdout.write("\n")
            raise SystemExit(completed.returncode or 1)
    return status(executed=True, reason="short smoke finished; this is not a completed campaign", runs=runs)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="run a short libFuzzer smoke")
    parser.add_argument("--seconds", type=int, default=5, help="per-target max_total_time when executing")
    parser.add_argument("--require-execution", action="store_true", help="fail unless a fuzzer actually ran")
    args = parser.parse_args()
    if args.execute:
        report = execute(args.seconds)
    else:
        report = status(
            executed=False,
            reason="default invocation does not run libFuzzer; pass --execute on a toolchain with cargo-fuzz",
        )
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if args.require_execution and not report["executed"]:
        return 2
    if report["fuzz_campaign_complete"] or report["independent_audit"] or report["live_trading_authorized"]:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
