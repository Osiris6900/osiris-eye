"""#367 E2E: one verified receipt -> persisted Python ledger -> one paper order.

Single-host only: the receipt arrives over a local socketpair with kernel
peer credentials (same process), so this proves the Python ledger/OMS
contract, not two-host delivery. Two-host evidence stays pending/external.
Paper-only throughout: no broker, live execution stays disabled.
"""

import hashlib
import json
import os
import socket
import struct
from datetime import UTC, datetime
from decimal import Decimal

import pytest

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

NOW = datetime(2026, 11, 12, 19, 0, tzinfo=UTC)


def _deliver(consumer, event):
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


@pytest.fixture
def flow(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "execution.db"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.db"))
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    monkeypatch.setenv("OSIRIS_P2P_INGEST_ENABLED", "1")
    monkeypatch.setenv("OSIRIS_RECEIPT_PAPER_ENABLED", "1")
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    execution.initialize_paper_account("1000")
    ledger = RecipientReceiptLedger(str(tmp_path / "receipts.db"))
    consumer = VerifiedReceiptConsumer(ledger, sender_peer_id="sender")
    scheduler = ReceiptRetryScheduler(str(tmp_path / "retry.db"), ledger, enabled=True)
    raw = json.dumps({"last": "100", "source_mode": "synthetic"})
    observation = {
        "schema": "osiris.observation.v1",
        "instrument": "TEST",
        "provider": "synthetic-fixture",
        "observed_at": NOW.isoformat(),
        "payload": raw,
        "payload_sha256": hashlib.sha256(raw.encode()).hexdigest(),
    }
    policy = AdmissionDecision({"recipient"}, set())
    assert scheduler.schedule(observation, "recipient", now=int(NOW.timestamp()))
    scheduler.advance(
        publish=lambda *_: {
            "status": "tracked",
            "message_id": "message",
            "envelope_sha256": "a" * 64,
        },
        allowed_providers={"synthetic-fixture"},
        policy=policy,
        now=int(NOW.timestamp()),
    )
    event = {
        "schema": VERIFIED_EVENT_SCHEMA,
        "provenance": VERIFIED_EVENT_PROVENANCE,
        "event_id": "event-367",
        "sender_peer_id": "sender",
        "recipient_peer_id": "recipient",
        "message_id": "message",
        "envelope_sha256": "a" * 64,
        "accepted_at": int(NOW.timestamp()),
    }
    args = {
        "observation_key": ":".join(
            (observation["provider"], "TEST", observation["payload_sha256"])
        ),
        "recipient": "recipient",
        "policy": policy,
        "allowed_providers": {"synthetic-fixture"},
        "strategy_id": "fixture-v1",
        "signals": [0, 1],
        "asset_returns": [0, 0.01],
        "quantity": "1",
        "fee": "1",
        "risk_service_available": True,
        "now": NOW,
        "feed_policy": {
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
        },
    }
    store = ResearchStore(str(tmp_path / "research.db"))
    return scheduler, consumer, store, event, args


def _run(flow, **changes):
    scheduler, consumer, store, _event, args = flow
    return execute_receipted_observation(scheduler, consumer, store, **{**args, **changes})


def _account():
    status = execution.execution_status()
    assert status["reconciliation"]["passed"] is True
    assert status["reconciliation"]["breaks"] == []
    assert status["reconciliation"]["mismatches"] == []
    return status["account"]


def test_single_verified_receipt_single_paper_order_reconciled_e2e(flow):
    scheduler, consumer, store, event, args = flow
    before = _account()
    assert Decimal(before["cash"]) == Decimal(1000)
    assert before["fill_count"] == 0
    assert consumer.ledger.counts() == {"pending": 1, "acknowledged": 0, "unconfirmed": 0}

    # No verified receipt yet: no order, no account delta.
    with pytest.raises(ValueError, match="verified_receipt_required"):
        _run(flow)
    assert _account()["fill_count"] == 0

    # Verified receipt persists in the Python ledger exactly once, even when
    # the same event is redelivered, and survives reopening the ledger.
    assert _deliver(consumer, event) == "applied"
    assert _deliver(consumer, event) == DUPLICATE
    scheduler.advance(
        publish=lambda *_: pytest.fail("republished acknowledged observation"),
        allowed_providers=args["allowed_providers"],
        policy=args["policy"],
        now=int(NOW.timestamp()),
    )
    reopened = VerifiedReceiptConsumer(
        RecipientReceiptLedger(consumer.ledger.path), sender_peer_id="sender"
    )
    assert reopened.ledger.counts() == {"pending": 0, "acknowledged": 1, "unconfirmed": 0}
    persisted = reopened.verified_event("message", "recipient", "a" * 64)
    assert persisted["event_id"] == "event-367"
    assert persisted["rust_pid"] == os.getpid()

    # One execution: one filled paper order, exact accounting deltas.
    first = execute_receipted_observation(
        scheduler, reopened, ResearchStore(store.database_path), **args
    )
    assert first["order"]["status"] == "filled"
    assert first["receipt"]["event_id"] == "event-367"
    assert first["intent_trace"]["event_id"] == "event-367"
    assert first["intent_trace"]["order_state"] == "filled"
    assert first["live_execution"] is False
    assert first["broker_order_submitted"] is False
    assert first["receipt_is_order_approval"] is False
    after = _account()
    # BUY 1 @ 100 + fee 1: cash -101, position +1, unrealized = -fee.
    assert Decimal(after["cash"]) - Decimal(before["cash"]) == Decimal(-101)
    assert Decimal(after["unrealized_pnl"]) == Decimal(-1)
    assert after["fill_count"] == 1
    positions = {row["symbol"]: row for row in after["positions"]}
    assert Decimal(positions["TEST"]["quantity"]) == Decimal(1)
    fields = {row["field"]: row for row in first["reconciliation"]["fields"]}
    assert all(row["match"] for row in fields.values())
    assert Decimal(fields["cash"]["expected"]) == Decimal(after["cash"])

    # Replay of the same receipt/economics: original order, no second fill.
    replay = _run(flow)
    assert replay["replayed"] is True
    assert replay["trace_id"] == first["trace_id"]
    assert _account()["fill_count"] == 1
    assert Decimal(_account()["cash"]) == Decimal(after["cash"])

    # The same verified receipt under a different strategy must not mint a
    # second paper order: one receipt, one submitted order, fail closed.
    with pytest.raises(ValueError, match="receipt_order_already_claimed"):
        _run(flow, strategy_id="fixture-v2")
    assert _account()["fill_count"] == 1
    assert Decimal(_account()["cash"]) == Decimal(after["cash"])
    submitted = [
        trace
        for trace in list_receipt_intent_traces("event-367")
        if trace["order_state"] != "not_submitted"
    ]
    assert len(submitted) == 1
    assert submitted[0]["paper_order_trace_id"] == first["trace_id"]

    # Failure trace: a risk-blocked attempt is recorded, creates no fill and
    # leaves the reconciled account untouched.
    execution.set_kill_switch(True)
    blocked = _run(flow, strategy_id="fixture-blocked")
    assert blocked["order"]["status"] == "not_submitted"
    assert blocked["intent_trace"]["intent_status"] == "BLOCKED_BY_RISK"
    assert blocked["live_execution"] is False
    assert blocked["broker_order_submitted"] is False
    assert _account()["fill_count"] == 1
    assert Decimal(_account()["cash"]) == Decimal(after["cash"])


def test_blocked_attempt_does_not_consume_the_receipt(flow):
    scheduler, consumer, _store, event, args = flow
    assert _deliver(consumer, event) == "applied"
    scheduler.advance(
        publish=lambda *_: pytest.fail("republished acknowledged observation"),
        allowed_providers=args["allowed_providers"],
        policy=args["policy"],
        now=int(NOW.timestamp()),
    )
    execution.set_kill_switch(True)
    blocked = _run(flow, strategy_id="fixture-blocked-first")
    assert blocked["order"]["status"] == "not_submitted"
    assert _account()["fill_count"] == 0
    execution.set_kill_switch(False)
    filled = _run(flow, strategy_id="fixture-approved-second")
    assert filled["order"]["status"] == "filled"
    assert _account()["fill_count"] == 1
    with pytest.raises(ValueError, match="receipt_order_already_claimed"):
        _run(flow, strategy_id="fixture-third")
    assert _account()["fill_count"] == 1
