"""Production wiring of #729 convergence primitives into the receipt path.

Rust gate: services/p2p-node/src/convergence.rs (HLC, identity binding,
equivocation guard, quorum fence) on signature-verified receipts.
Python bridge: HybridLogicalClock + NodeSync in VerifiedReceiptConsumer.
Same-host only; independent-host evidence remains pending external.
Paper-only: nothing here authorizes live trading.
"""
import json
import os
import socket
import struct

import pytest

from osiris_api.recipient_receipt_ledger import RecipientReceiptLedger
from osiris_api.research_lab.network_convergence import NodeSync
from osiris_api.verified_receipt_consumer import VerifiedReceiptConsumer
from osiris_api.verified_receipt_event import (
    VERIFIED_EVENT_PROVENANCE,
    VERIFIED_EVENT_SCHEMA,
)
from osiris_api.verified_receipt_unix import receive_verified_receipt


def payload(event_id="evt-1", recipient="peer-2", digest="a" * 64,
            message_id="message-1", accepted_at=1000):
    return {
        "schema": VERIFIED_EVENT_SCHEMA,
        "event_id": event_id,
        "sender_peer_id": "peer-1",
        "recipient_peer_id": recipient,
        "message_id": message_id,
        "envelope_sha256": digest,
        "accepted_at": accepted_at,
        "provenance": VERIFIED_EVENT_PROVENANCE,
    }


def setup(tmp_path):
    ledger = RecipientReceiptLedger(str(tmp_path / "receipts.sqlite3"))
    ledger.register("message-1", "peer-2", "a" * 64, now=990)
    return ledger, VerifiedReceiptConsumer(ledger, sender_peer_id="peer-1")


def deliver(consumer, event, *, now):
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        body = json.dumps(event).encode()
        left.sendall(struct.pack("!I", len(body)) + body)
        return receive_verified_receipt(
            right, consumer, expected_rust_pid=os.getpid(),
            expected_rust_uid=os.getuid(), now=now,
        )
    finally:
        left.close()
        right.close()


def test_equivocating_copy_of_applied_event_is_rejected(tmp_path):
    ledger, consumer = setup(tmp_path)
    assert deliver(consumer, payload(), now=1000) == "applied"
    # Same event_id, different digest: NodeSync equivocation, caught
    # before any ledger write; the original ack is untouched.
    with pytest.raises(ValueError, match="receipt_event_id_conflict"):
        deliver(consumer, payload(digest="b" * 64), now=1000)
    assert ledger.counts() == {"pending": 0, "acknowledged": 1, "unconfirmed": 0}
    # Identical re-delivery still resolves as a durable duplicate.
    assert deliver(consumer, payload(), now=1001) == "duplicate"


def test_rejected_event_does_not_consume_its_id(tmp_path):
    # Peek-then-record: a delivery the ledger rejects (unknown row)
    # must not poison the corrected delivery under the same event_id.
    _ledger, consumer = setup(tmp_path)
    with pytest.raises(ValueError, match="not_pending"):
        deliver(consumer, payload(event_id="evt-2", recipient="unknown"), now=1000)
    assert deliver(consumer, payload(event_id="evt-2"), now=1000) == "applied"


def test_digest_mismatch_then_corrected_delivery_still_applies(tmp_path):
    ledger, consumer = setup(tmp_path)
    with pytest.raises(ValueError, match="digest_mismatch"):
        deliver(consumer, payload(digest="b" * 64), now=1000)
    assert ledger.counts()["pending"] == 1
    assert deliver(consumer, payload(), now=1000) == "applied"


def test_nodesync_peek_classifies_without_recording():
    sync = NodeSync()
    event = {
        "event_id": "evt-1", "node_id": "node-a", "key": "receipt:x",
        "value": {"envelope_sha256": "a" * 64},
        "physical_ms": 1000, "counter": 0,
    }
    assert sync.peek(event)["status"] == "new"
    assert sync.peek(event)["status"] == "new"  # peek recorded nothing
    sync.merge([event])
    assert sync.peek(event)["status"] == "duplicate"
    equivocating = {**event, "value": {"envelope_sha256": "b" * 64}}
    assert sync.peek(equivocating)["status"] == "equivocation"
    # The equivocating copy was only peeked, so the original stays live.
    assert sync.snapshot()["state"]["receipt:x"]["envelope_sha256"] == "a" * 64
