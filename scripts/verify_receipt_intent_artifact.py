#!/usr/bin/env python3
"""Check a single-runner receipt-intent artifact. Never accepts gate T19.

The checker recomputes ledger and intent ids from the artifact fields. It does
not execute the artifact, contact a broker, or treat a socketpair run as
independent-host evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.receipt_intent_trace import (
    TRACE_SCHEMA,
    ledger_correlation_id,
    paper_intent_id,
)

SCHEMA = "osiris.single-runner-receipt-intent.v1"
REQUIRED_LIMITATIONS = (
    "single-runner",
    "socketpair",
    "not a substitute",
    "does not accept T19",
)


def verify(report: dict, raw: bytes, sidecar: str, *, artifact_name: str) -> list[str]:
    errors = []
    digest = hashlib.sha256(raw).hexdigest()
    if sidecar != digest + "  " + artifact_name + "\n":
        errors.append("digest sidecar mismatch")
    if report.get("schema") != SCHEMA or report.get("passed") is not True:
        errors.append("passed single-runner report required")
    expected = {
        "evidence_class": "single-runner-process",
        "rust_e2ee_exercised": False,
        "kernel_socketpair_receipt": True,
        "independent_hosts_verified": False,
        "independent_review_verified": False,
        "t19_gate_accepted": False,
        "release_gate_accepted": False,
        "live_execution": False,
        "broker_order_submitted": False,
        "duplicate_delivery_disposition": "duplicate",
        "ledger_acknowledged_count": 1,
        "fill_count": 1,
        "cash": "899",
        "reconciliation_passed": True,
        "replayed_without_second_fill": True,
        "reopened_in_new_process": True,
    }
    for name, value in expected.items():
        if report.get(name) != value:
            errors.append(name + " mismatch")
    limitations = report.get("limitations")
    if not isinstance(limitations, list) or any(not isinstance(item, str) for item in limitations):
        errors.append("limitations required")
    else:
        text = "\n".join(limitations)
        for phrase in REQUIRED_LIMITATIONS:
            if phrase not in text:
                errors.append("limitation missing: " + phrase)
    traces = report.get("traces")
    if not isinstance(traces, list) or len(traces) != 2:
        return errors + ["two intent traces required"]
    seen = set()
    statuses = set()
    event_id = None
    correlation = None
    for trace in traces:
        if not isinstance(trace, dict) or trace.get("schema") != TRACE_SCHEMA:
            errors.append("trace schema mismatch")
            continue
        if trace.get("live_execution") is not False or trace.get("broker_order_submitted") is not False:
            errors.append("trace claims live execution")
        if event_id is None:
            event_id = trace.get("event_id")
            correlation = trace.get("ledger_correlation_id")
        elif trace.get("event_id") != event_id or trace.get("ledger_correlation_id") != correlation:
            errors.append("traces do not share one receipt and ledger correlation")
        intent = trace.get("paper_order_trace_id")
        if intent in seen:
            errors.append("duplicate paper order trace")
        seen.add(intent)
        statuses.add((trace.get("intent_status"), trace.get("order_state")))
        try:
            actual_correlation = ledger_correlation_id(
                trace["message_id"], trace["recipient_peer_id"], trace["envelope_sha256"]
            )
            actual_intent = paper_intent_id(
                event_id=trace["event_id"],
                ledger_correlation_id=trace["ledger_correlation_id"],
                paper_order_trace_id=trace["paper_order_trace_id"],
                strategy_id=trace["strategy_id"],
                observation_key=trace["observation_key"],
                side=trace["side"],
                quantity=trace["quantity"],
                price=trace["price"],
                fee=trace["fee"],
                intent_status=trace["intent_status"],
                order_state=trace["order_state"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            errors.append("trace id recompute failed: " + str(exc))
            continue
        if actual_correlation != trace.get("ledger_correlation_id"):
            errors.append("ledger correlation id mismatch")
        if actual_intent != trace.get("paper_intent_id"):
            errors.append("paper intent id mismatch")
    if statuses != {("PAPER_INTENT_APPROVED", "filled"), ("BLOCKED_BY_RISK", "not_submitted")}:
        errors.append("success and failure traces required")
    return errors


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path, required=True)
    args = parser.parse_args(argv)
    raw = args.artifact.read_bytes()
    sidecar_path = args.artifact.with_suffix(args.artifact.suffix + ".sha256")
    errors = verify(
        json.loads(raw), raw, sidecar_path.read_text(), artifact_name=args.artifact.name,
    )
    print(json.dumps({
        "passed_offline_check": not errors,
        "t19_gate_accepted": False,
        "independent_hosts_verified": False,
        "errors": errors,
    }, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
