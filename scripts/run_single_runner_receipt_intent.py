#!/usr/bin/env python3
"""Single-runner proof of idempotent receipt delivery and a paper intent trace.

A local socketpair stands in for the Rust verifier. One verified event is
delivered twice, stored once, and linked to one filled paper intent plus one
risk-blocked intent. A second Python process re-reads the same files.

This is process-level evidence on one machine. It is not Rust E2EE, not an
independent-host run, and it does not accept gate T19 or enable live trading.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api import paper_execution as execution
from osiris_api.data_store import ResearchStore
from osiris_api.paper_receipt_execution import execute_receipted_observation
from osiris_api.receipt_gated_retry import AdmissionDecision, ReceiptRetryScheduler
from osiris_api.receipt_intent_trace import list_receipt_intent_traces
from osiris_api.recipient_receipt_ledger import RecipientReceiptLedger
from osiris_api.verified_receipt_consumer import VerifiedReceiptConsumer
from osiris_api.verified_receipt_event import (
    DUPLICATE,
    VERIFIED_EVENT_PROVENANCE,
    VERIFIED_EVENT_SCHEMA,
)
from osiris_api.verified_receipt_unix import receive_verified_receipt

SCHEMA = "osiris.single-runner-receipt-intent.v1"
NOW = datetime(2026, 11, 12, 19, 0, tzinfo=UTC)
LIMITATIONS = [
    "single-runner process on one machine",
    "verified receipt delivered over a local AF_UNIX socketpair, not GossipSub and not a remote peer",
    "synthetic market observation and strategy; not a vendor feed",
    "not a substitute for scripts/run_receipt_paper_acceptance.py",
    "does not accept T19; independent-host capacity, failover, and reviewer signoff remain blocked",
]


def _acknowledge(consumer, event):
    left, right = socket.socketpair()
    try:
        raw = json.dumps(event).encode()
        left.sendall(struct.pack("!I", len(raw)) + raw)
        return receive_verified_receipt(
            right,
            consumer,
            expected_rust_pid=os.getpid(),
            expected_rust_uid=os.getuid(),
            now=int(NOW.timestamp()),
        )
    finally:
        left.close()
        right.close()


def _read_child(spec: Path) -> dict:
    data = json.loads(spec.read_text())
    os.environ["OSIRIS_PAPER_EXECUTION_DB"] = data["paper_db"]
    ledger = RecipientReceiptLedger(data["ledger"])
    consumer = VerifiedReceiptConsumer(ledger, sender_peer_id="sender")
    event = consumer.verified_event(data["message_id"], data["recipient"], data["digest"])
    if event is None:
        raise RuntimeError("reopened_receipt_missing")
    report = {
        "acknowledged": ledger.counts()["acknowledged"],
        "event_id": event["event_id"],
        "traces": list_receipt_intent_traces(data["event_id"]),
        "fill_count": execution.snapshot()["fill_count"],
        "live_execution": False,
        "broker_order_submitted": False,
    }
    print(json.dumps(report, sort_keys=True))
    return report


def run(directory: Path) -> dict:
    if os.getenv("OSIRIS_ENABLE_LIVE_EXECUTION"):
        raise RuntimeError("live_execution_environment_refused")
    from osiris_api.control_plane.clock import use_labelled_process_clock

    # This process is a labelled single-runner fixture. It does not read host NTP.
    use_labelled_process_clock()
    paper = directory / "paper.db"
    ledger_path = directory / "receipts.db"
    environment = {
        "OSIRIS_PAPER_EXECUTION_DB": str(paper),
        "OSIRIS_INSTRUMENT_DB_PATH": str(directory / "instruments.db"),
        "OSIRIS_INSTRUMENT_FIXTURE": str(
            ROOT / "services/quant-api/src/osiris_api/instrument_master_fixture.json"
        ),
        "OSIRIS_P2P_INGEST_ENABLED": "1",
        "OSIRIS_RECEIPT_PAPER_ENABLED": "1",
    }
    previous = {name: os.environ.get(name) for name in environment}
    os.environ.update(environment)
    os.environ.pop("OSIRIS_ENABLE_LIVE_EXECUTION", None)
    try:
        execution.initialize_paper_account("1000")
        ledger = RecipientReceiptLedger(str(ledger_path))
        consumer = VerifiedReceiptConsumer(ledger, sender_peer_id="sender")
        scheduler = ReceiptRetryScheduler(str(directory / "retry.db"), ledger, enabled=True)
        raw = json.dumps({"last": "100", "source_mode": "synthetic"})
        observation = {
            "schema": "osiris.observation.v1",
            "instrument": "TEST",
            "provider": "synthetic-fixture",
            "observed_at": NOW.isoformat(),
            "payload": raw,
            "payload_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        }
        key = ":".join((observation["provider"], "TEST", observation["payload_sha256"]))
        policy = AdmissionDecision({"recipient"}, set())
        if not scheduler.schedule(observation, "recipient", now=int(NOW.timestamp())):
            raise RuntimeError("observation_not_scheduled")
        published = scheduler.advance(
            publish=lambda *_: {
                "status": "tracked",
                "message_id": "message",
                "envelope_sha256": "a" * 64,
            },
            allowed_providers={"synthetic-fixture"},
            policy=policy,
            now=int(NOW.timestamp()),
        )
        if len(published) != 1 or published[0]["state"] != "published":
            raise RuntimeError("observation_not_published")
        feed_policy = {
            "synthetic-fixture": {
                "authorized_source": "disposable-fixture-only",
                "entitlement_reference": "synthetic-only",
                "redistribution_rights": "permitted",
                "availability_timestamps_required": True,
                "instruments": ["TEST"],
                "quality_review": {
                    "status": "passed",
                    "reviewer": "fixture",
                    "reviewed_at": NOW.isoformat(),
                },
            }
        }
        args = {
            "observation_key": key,
            "recipient": "recipient",
            "policy": policy,
            "allowed_providers": {"synthetic-fixture"},
            "strategy_id": "fixture-v1",
            "signals": [0, 1],
            "asset_returns": [0, 0.01],
            "quantity": "1",
            "fee": "1",
            "risk_service_available": True,
            "source_mode": "synthetic",
            "now": NOW,
            "feed_policy": feed_policy,
        }
        store = ResearchStore(str(directory / "research.db"))
        if execution.snapshot()["fill_count"] != 0:
            raise RuntimeError("account_started_with_a_fill")
        try:
            execute_receipted_observation(scheduler, consumer, store, **args)
        except ValueError as exc:
            if str(exc) != "verified_receipt_required":
                raise
        else:
            raise RuntimeError("paper_execution_preceded_verified_receipt")
        if execution.snapshot()["fill_count"] != 0:
            raise RuntimeError("prereceipt_fill_created")
        event = {
            "schema": VERIFIED_EVENT_SCHEMA,
            "provenance": VERIFIED_EVENT_PROVENANCE,
            "event_id": "event",
            "sender_peer_id": "sender",
            "recipient_peer_id": "recipient",
            "message_id": "message",
            "envelope_sha256": "a" * 64,
            "accepted_at": int(NOW.timestamp()),
        }
        first_delivery = _acknowledge(consumer, event)
        second_delivery = _acknowledge(consumer, event)
        if first_delivery != "applied" or second_delivery != DUPLICATE:
            raise RuntimeError("receipt_delivery_not_idempotent")
        if ledger.counts()["acknowledged"] != 1:
            raise RuntimeError("receipt_ledger_duplicated")

        def refuse_republish(*_args, **_kwargs):
            raise RuntimeError("republished")

        scheduler.advance(
            publish=refuse_republish,
            allowed_providers={"synthetic-fixture"},
            policy=policy,
            now=int(NOW.timestamp()),
        )
        filled = execute_receipted_observation(scheduler, consumer, store, **args)
        replay = execute_receipted_observation(scheduler, consumer, store, **args)
        execution.set_kill_switch(True)
        blocked = execute_receipted_observation(
            scheduler, consumer, store, **{**args, "strategy_id": "fixture-blocked"}
        )
        account = execution.snapshot()
        if (
            filled["order"]["status"] != "filled"
            or replay["replayed"] is not True
            or replay["intent_trace"] != filled["intent_trace"]
            or blocked["order"]["status"] != "not_submitted"
            or blocked["intent_trace"]["intent_status"] != "BLOCKED_BY_RISK"
            or account["fill_count"] != 1
            or account["cash"] != "899"
            or account["live_execution"] is not False
            or account["broker_order_submitted"] is not False
            or execution.reconcile()["passed"] is not True
            or ledger.counts()["acknowledged"] != 1
        ):
            raise RuntimeError("receipt_intent_trace_mismatch")
        spec = directory / "reopen.json"
        spec.write_text(json.dumps({
            "paper_db": str(paper),
            "ledger": str(ledger_path),
            "event_id": event["event_id"],
            "message_id": event["message_id"],
            "recipient": event["recipient_peer_id"],
            "digest": event["envelope_sha256"],
        }))
        child = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--read", str(spec)],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if child.returncode != 0:
            raise RuntimeError("reopen_failed: " + child.stderr[-1000:])
        reopened = json.loads(child.stdout)
        traces = sorted(
            (filled["intent_trace"], blocked["intent_trace"]),
            key=lambda item: item["paper_order_trace_id"],
        )
        if (
            reopened["acknowledged"] != 1
            or reopened["fill_count"] != 1
            or reopened["traces"] != traces
            or reopened["live_execution"] is not False
        ):
            raise RuntimeError("reopened_ledger_mismatch")
        return {
            "schema": SCHEMA,
            "evidence_class": "single-runner-process",
            "passed": True,
            "rust_e2ee_exercised": False,
            "kernel_socketpair_receipt": True,
            "independent_hosts_verified": False,
            "independent_review_verified": False,
            "t19_gate_accepted": False,
            "release_gate_accepted": False,
            "live_execution": False,
            "broker_order_submitted": False,
            "duplicate_delivery_disposition": second_delivery,
            "ledger_acknowledged_count": 1,
            "fill_count": 1,
            "cash": account["cash"],
            "reconciliation_passed": True,
            "replayed_without_second_fill": True,
            "reopened_in_new_process": True,
            "traces": traces,
            "limitations": LIMITATIONS,
        }
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--read", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.read:
        _read_child(args.read)
        return 0
    if not args.output:
        parser.error("--output is required")
    if args.output.exists():
        parser.error("output exists; refusing overwrite")
    try:
        with tempfile.TemporaryDirectory(prefix="osiris-receipt-intent-") as folder:
            report = run(Path(folder))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        report = {
            "schema": SCHEMA,
            "evidence_class": "single-runner-process",
            "passed": False,
            "error": str(exc),
            "rust_e2ee_exercised": False,
            "t19_gate_accepted": False,
            "release_gate_accepted": False,
            "live_execution": False,
            "broker_order_submitted": False,
            "independent_hosts_verified": False,
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode()
    with args.output.open("xb") as handle:
        handle.write(raw)
    args.output.with_suffix(args.output.suffix + ".sha256").write_text(
        hashlib.sha256(raw).hexdigest() + "  " + args.output.name + "\n"
    )
    print(json.dumps({
        "passed": report["passed"],
        "evidence_class": report["evidence_class"],
        "t19_gate_accepted": False,
        "error": report.get("error"),
    }))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
