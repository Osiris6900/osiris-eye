#!/usr/bin/env python3
"""Single-process clock-drift and ordering self-check.

The report is always BLOCKED for independent-host acceptance. Exit 0 means
the injected within-drift case admitted and the excessive-drift case failed
closed, or that an operator sample file was inside the drift bound. It does
not mean a release gate passed.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.control_plane.clock_ordering import (  # noqa: E402
    ClockOrderGate,
    admit_mesh,
    assess_operator_samples,
)
from osiris_api.control_plane.database import Database, digest  # noqa: E402

UNBLOCK = (
    "At least two computers that are not the same machine and not loopback",
    "Operator-captured chrony or ntpd offset from each host against the agreed source",
    "Hostnames, UTC capture time, offset, stratum, and round trip in the sample file",
    "A named reviewer who accepts that capture; this process cannot sign that acceptance",
)
CONTENT = digest({"kind": "clock-drift-self-check"})


def _sample(offset: int, at: int) -> dict:
    return {
        "offset_ms": offset,
        "round_trip_ms": 15,
        "stratum": 2,
        "time_source_authenticated": False,
        "os_clock_changed": False,
        "sampled_at": at,
    }


def run_self_check() -> dict:
    """Inject two clocks in this process. This is not a multi-host test."""
    now = 1_700_000_000
    with tempfile.TemporaryDirectory(prefix="osiris-clock-") as directory:
        root = Path(directory)
        healthy = ClockOrderGate(
            Database(str(root / "healthy.db")), clock=lambda: now, peer_id="injected-a"
        )
        drifted = ClockOrderGate(
            Database(str(root / "drifted.db")), clock=lambda: now, peer_id="injected-b"
        )
        within = healthy.record_sample(_sample(10, now))
        excessive = drifted.record_sample(_sample(5_000, now))
        mesh_refused = False
        mesh_reason = ""
        try:
            admit_mesh([healthy, drifted], "origin-a", 1, "event-1", now * 1000, CONTENT)
        except ValueError as exc:
            mesh_refused = True
            mesh_reason = str(exc)
        drifted.record_sample(_sample(12, now))
        admitted = admit_mesh([healthy, drifted], "origin-a", 1, "event-1", now * 1000, CONTENT)
        passed = (
            within["admitted"] is True
            and within["time_source_authenticated"] is False
            and excessive["action"] == "fail_closed"
            and excessive["reasons"] == ["excessive_clock_drift"]
            and mesh_refused
            and mesh_reason == "excessive_clock_drift"
            and len(admitted) == 2
            and all(item["live_trading_authorized"] is False for item in admitted)
            and healthy.events("origin-a")[0]["seq"] == 1
        )
    return {
        "status": "BLOCKED",
        "self_check_passed": passed,
        "evidence_level": "single_host_injected_clock",
        "independent_host_verified": False,
        "independent_hosts": False,
        "release_gate_accepted": False,
        "live_trading_authorized": False,
        "within_drift_admitted": within["admitted"],
        "excessive_reasons": excessive["reasons"],
        "mesh_refused_reason": mesh_reason,
        "limitation": (
            "Single-process injected clocks on one machine. "
            "Not independent-host synchronization evidence."
        ),
        "unblock": list(UNBLOCK),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=Path, help="operator sample bundle to score")
    parser.add_argument("--output", type=Path, help="write the JSON report to this path")
    args = parser.parse_args(argv)
    try:
        if args.samples:
            report = assess_operator_samples(json.loads(args.samples.read_text()))
            code = 0 if report["drift_check"] == "within_bound" else 1
        else:
            report = run_self_check()
            code = 0 if report["self_check_passed"] else 1
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(exc, file=sys.stderr)
        return 1
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(text)
    else:
        sys.stdout.write(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
