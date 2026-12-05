#!/usr/bin/env python3
"""Single-process incident latch self-check.

The report stays BLOCKED. Exit 0 means the injected drift case latched the
kill switch and a later in-bound sample did not admit until resolution. It
does not mean an operator accepted the control, and it does not clear a
paper-ledger kill switch.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.control_plane.clock_ordering import ClockOrderGate  # noqa: E402
from osiris_api.control_plane.database import Database, digest  # noqa: E402
from osiris_api.control_plane.incidents import IncidentService  # noqa: E402

CONTENT = digest({"kind": "incident-self-check"})
UNBLOCK = (
    "A named operator who runs this control on the real control database",
    "Confirmation that the paper kill switch was engaged and was not auto-cleared",
    "Independent review of the incident record for that drill",
    "This process cannot sign operator acceptance or release a paper kill switch",
)


def _sample(offset: int, at: int) -> dict:
    return {
        "offset_ms": offset,
        "round_trip_ms": 12,
        "stratum": 2,
        "time_source_authenticated": False,
        "os_clock_changed": False,
        "sampled_at": at,
    }


def run_self_check() -> dict:
    now = 1_700_000_000
    with tempfile.TemporaryDirectory(prefix="osiris-incident-") as directory:
        db = Database(str(Path(directory) / "control.db"))
        gate = ClockOrderGate(db, clock=lambda: now, peer_id="injected")
        service = IncidentService(db, clock=lambda: now)
        gate.record_sample(_sample(5_000, now))
        opened = service.open_from_drift(gate)
        refused = False
        try:
            gate.admit("origin-a", 1, "event-1", now * 1000, CONTENT)
        except ValueError as exc:
            refused = str(exc) == "operational_kill_switch_active"
        gate.record_sample(_sample(5, now))
        still_refused = False
        try:
            gate.admit("origin-a", 1, "event-1", now * 1000, CONTENT)
        except ValueError as exc:
            still_refused = str(exc) == "operational_kill_switch_active"
        resolved = service.resolve(opened["incident_id"], "self-check", "injected recovery", gate)
        admitted = gate.admit("origin-a", 1, "event-1", now * 1000, CONTENT)
        status = service.status()
        passed = (
            opened["kill_latched"] is True
            and opened["paper_kill_switch_released"] is False
            and refused
            and still_refused
            and resolved["kind"] == "resolved"
            and resolved["paper_kill_switch_released"] is False
            and admitted["seq"] == 1
            and status["kill_switch_latched"] is False
            and status["independent_operator_accepted"] is False
        )
    return {
        "status": "BLOCKED",
        "self_check_passed": passed,
        "evidence_level": "single_process_injected_incident",
        "independent_operator_accepted": False,
        "independent_hosts": False,
        "release_gate_accepted": False,
        "live_trading_authorized": False,
        "paper_kill_switch_released": False,
        "paper_kill_invoked": False,
        "limitation": (
            "Single-process injected clocks. The paper ledger kill switch was "
            "not called. Not an operator drill and not independent acceptance."
        ),
        "unblock": list(UNBLOCK),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        report = run_self_check()
        code = 0 if report["self_check_passed"] else 1
    except (OSError, ValueError) as exc:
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
