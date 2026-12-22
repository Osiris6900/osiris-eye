"""Durable link from one verified receipt to one paper intent.

The canonical paper database stores the trace. A verified receipt is not an
order approval. Replaying the same receipt and economics returns the original
row. A different economics or outcome for that pair fails closed. Nothing in
this module submits a broker order.
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any

from .control_plane.database import digest
from .paper_authority import hold_paper_authority
from .receipt_claim_rust import rust_verify_receipt_claim

TRACE_SCHEMA = "osiris.receipt-intent-trace.v1"
LEDGER_SCHEMA = "osiris.receipt-ledger-correlation.v1"
INTENT_SCHEMA = "osiris.receipt-paper-intent.v1"
_INTENT_STATUSES = frozenset({
    "PAPER_INTENT_APPROVED",
    "BLOCKED_BY_RISK",
    "PAPER_HOLD",
})
_SIDES = frozenset({"BUY", "SELL", "HOLD"})
_ORDER_STATES = frozenset({
    "not_submitted",
    "accepted",
    "partially_filled",
    "filled",
    "cancelled",
    "rejected",
})
_COLUMNS = (
    "event_id",
    "paper_order_trace_id",
    "ledger_correlation_id",
    "paper_intent_id",
    "message_id",
    "recipient_peer_id",
    "envelope_sha256",
    "sender_peer_id",
    "rust_pid",
    "rust_uid",
    "accepted_at",
    "strategy_id",
    "observation_key",
    "side",
    "quantity",
    "price",
    "fee",
    "intent_status",
    "order_state",
    "fingerprint",
)


def durable_order_state(order: dict) -> str:
    """Use the stored paper state, not a replay label."""
    if not isinstance(order, dict):
        raise TypeError("receipt_intent_order_state_missing")
    if order.get("status") == "not_submitted" and "state" not in order:
        return "not_submitted"
    state = order.get("state")
    if not isinstance(state, str) or state not in _ORDER_STATES:
        raise ValueError("receipt_intent_order_state_missing")
    return state


def ledger_correlation_id(message_id: str, recipient_peer_id: str, envelope_sha256: str) -> str:
    return digest({
        "schema": LEDGER_SCHEMA,
        "message_id": message_id,
        "recipient_peer_id": recipient_peer_id,
        "envelope_sha256": envelope_sha256,
    })


def paper_intent_id(
    *,
    event_id: str,
    ledger_correlation_id: str,
    paper_order_trace_id: str,
    strategy_id: str,
    observation_key: str,
    side: str,
    quantity: str,
    price: str,
    fee: str,
    intent_status: str,
    order_state: str,
) -> str:
    return digest({
        "schema": INTENT_SCHEMA,
        "event_id": event_id,
        "ledger_correlation_id": ledger_correlation_id,
        "paper_order_trace_id": paper_order_trace_id,
        "strategy_id": strategy_id,
        "observation_key": observation_key,
        "side": side,
        "quantity": quantity,
        "price": price,
        "fee": fee,
        "intent_status": intent_status,
        "order_state": order_state,
    })


def claim_receipt_paper_order(
    *, event_id: str, trace_id: str, fingerprint: str, material: dict | None = None
) -> None:
    """Atomically claim the single submitted paper order for one receipt.

    Idempotency keyed only by (strategy, observation) would let the same
    verified receipt mint a second fill under a different strategy. The
    claim is taken before submission, in the canonical paper database, so
    concurrent strategies cannot both pass. Re-claiming the identical
    trace/fingerprint (crash recovery, replay) is a no-op; any other trace
    for the same event fails closed with ``receipt_order_already_claimed``,
    including a submitted trace written before claims existed. A claim is
    consumed even if the OMS then rejects the order: one receipt, one
    submitted-order attempt. Risk-blocked/hold intents never claim.

    When the Rust receipt-claim verifier is configured (or required),
    the full claim ``material`` must pass Rust validation before the
    SQLite claim is touched; rejection/unavailability fails closed and
    no claim row is taken. Unconfigured and not required keeps the
    legacy Python-only decision, reported as such by
    ``receipt_claim_verifier_status``.
    """
    if os.getenv("OSIRIS_ENABLE_LIVE_EXECUTION"):
        raise ValueError("live_execution_disabled")
    event_id = _identifier(event_id, "receipt_intent_event_required")
    trace_id = _identifier(trace_id, "receipt_intent_trace_id_invalid")
    fingerprint = _hex64(fingerprint, "receipt_intent_fingerprint_invalid")
    if material is not None and (
        not isinstance(material, dict)
        or material.get("event_id") != event_id
        or material.get("paper_order_trace_id") != trace_id
        or material.get("fingerprint") != fingerprint
    ):
        raise ValueError("receipt_claim_material_mismatch")
    verified, reason = rust_verify_receipt_claim(material)
    if not verified:
        raise ValueError(reason)
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        hold_paper_authority(conn)
        _ensure_table(conn)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS receipt_paper_order_claims (
                event_id TEXT PRIMARY KEY,
                paper_order_trace_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                live_execution INTEGER NOT NULL CHECK (live_execution = 0),
                broker_order_submitted INTEGER NOT NULL
                    CHECK (broker_order_submitted = 0)
            )"""
        )
        claim = conn.execute(
            "SELECT paper_order_trace_id, fingerprint, live_execution, "
            "broker_order_submitted FROM receipt_paper_order_claims WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if claim is not None:
            if claim[2] != 0 or claim[3] != 0:
                raise ValueError("receipt_intent_trace_corrupt")
            if claim[0] != trace_id or claim[1] != fingerprint:
                raise ValueError("receipt_order_already_claimed")
            return
        legacy = conn.execute(
            "SELECT paper_order_trace_id, fingerprint FROM "
            "receipt_paper_intent_traces WHERE event_id=? "
            "AND order_state != 'not_submitted'",
            (event_id,),
        ).fetchall()
        if any(row[0] != trace_id or row[1] != fingerprint for row in legacy):
            raise ValueError("receipt_order_already_claimed")
        conn.execute(
            "INSERT INTO receipt_paper_order_claims VALUES (?,?,?,0,0)",
            (event_id, trace_id, fingerprint),
        )


def commit_receipt_intent_trace(
    *,
    event: dict,
    trace_id: str,
    strategy_id: str,
    observation_key: str,
    side: str,
    quantity: str,
    price: str,
    fee: str,
    intent_status: str,
    order_state: str,
    fingerprint: str,
) -> dict:
    """Insert one trace or return the identical durable row.

    A second writer token cannot commit. The same pair with different material
    raises ``receipt_intent_trace_conflict`` and leaves the original row.
    """
    if os.getenv("OSIRIS_ENABLE_LIVE_EXECUTION"):
        raise ValueError("live_execution_disabled")
    trace = _trace_from_parts(
        event=event,
        trace_id=trace_id,
        strategy_id=strategy_id,
        observation_key=observation_key,
        side=side,
        quantity=quantity,
        price=price,
        fee=fee,
        intent_status=intent_status,
        order_state=order_state,
        fingerprint=fingerprint,
    )
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        hold_paper_authority(conn)
        _ensure_table(conn)
        row = conn.execute(
            "SELECT * FROM receipt_paper_intent_traces "
            "WHERE event_id=? AND paper_order_trace_id=?",
            (trace["event_id"], trace["paper_order_trace_id"]),
        ).fetchone()
        if row is not None:
            if _public(row) != trace:
                raise ValueError("receipt_intent_trace_conflict")
            return trace
        if trace["order_state"] != "not_submitted":
            # Defense in depth for direct callers: a second submitted trace
            # for the same receipt can never be recorded as legitimate.
            other = conn.execute(
                "SELECT 1 FROM receipt_paper_intent_traces WHERE event_id=? "
                "AND order_state != 'not_submitted' AND paper_order_trace_id != ?",
                (trace["event_id"], trace["paper_order_trace_id"]),
            ).fetchone()
            if other is not None:
                raise ValueError("receipt_order_already_claimed")
        conn.execute(
            "INSERT INTO receipt_paper_intent_traces ("
            + ",".join(_COLUMNS)
            + ",live_execution,broker_order_submitted) VALUES ("
            + ",".join("?" for _ in _COLUMNS)
            + ",0,0)",
            tuple(trace[name] for name in _COLUMNS),
        )
    return trace


def read_receipt_intent_trace(event_id: str, paper_order_trace_id: str) -> dict | None:
    rows = list_receipt_intent_traces(event_id)
    for row in rows:
        if row["paper_order_trace_id"] == paper_order_trace_id:
            return row
    return None


def list_receipt_intent_traces(event_id: str | None = None) -> list[dict]:
    """Read committed traces. Opening a missing database returns no rows."""
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB")
    if not path or path == ":memory:" or not os.path.isfile(path):
        return []
    with sqlite3.connect(path, timeout=15) as conn:
        conn.row_factory = sqlite3.Row
        present = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipt_paper_intent_traces'"
        ).fetchone()
        if present is None:
            return []
        if event_id is None:
            rows = conn.execute(
                "SELECT * FROM receipt_paper_intent_traces ORDER BY event_id, paper_order_trace_id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM receipt_paper_intent_traces WHERE event_id=? "
                "ORDER BY paper_order_trace_id",
                (event_id,),
            ).fetchall()
    return [_public(row) for row in rows]


def _paper_db() -> str:
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB")
    if not path or path == ":memory:":
        raise ValueError("receipt_intent_requires_durable_paper_ledger")
    return path


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_paper_db(), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS receipt_paper_intent_traces (
            event_id TEXT NOT NULL,
            paper_order_trace_id TEXT NOT NULL,
            ledger_correlation_id TEXT NOT NULL,
            paper_intent_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            recipient_peer_id TEXT NOT NULL,
            envelope_sha256 TEXT NOT NULL,
            sender_peer_id TEXT NOT NULL,
            rust_pid INTEGER NOT NULL,
            rust_uid INTEGER NOT NULL,
            accepted_at INTEGER NOT NULL,
            strategy_id TEXT NOT NULL,
            observation_key TEXT NOT NULL,
            side TEXT NOT NULL,
            quantity TEXT NOT NULL,
            price TEXT NOT NULL,
            fee TEXT NOT NULL,
            intent_status TEXT NOT NULL,
            order_state TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            live_execution INTEGER NOT NULL CHECK (live_execution = 0),
            broker_order_submitted INTEGER NOT NULL CHECK (broker_order_submitted = 0),
            PRIMARY KEY (event_id, paper_order_trace_id)
        )"""
    )


def _identifier(value: object, reason: str, *, limit: int = 256) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit or any(
        ord(char) < 33 or ord(char) > 126 for char in value
    ):
        raise ValueError(reason)
    return value


def _hex64(value: object, reason: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(
        char not in "0123456789abcdef" for char in value
    ):
        raise ValueError(reason)
    return value


def _amount(value: object, *, positive: bool) -> str:
    if not isinstance(value, str) or not value or value[0] == "+" or any(
        char not in "0123456789." for char in value
    ):
        raise ValueError("receipt_intent_amount_invalid")
    if value.count(".") > 1:
        raise ValueError("receipt_intent_amount_invalid")
    whole, dot, fraction = value.partition(".")
    if not whole or (whole != "0" and whole[0] == "0") or (dot and (not fraction or fraction[-1] == "0")):
        raise ValueError("receipt_intent_amount_invalid")
    if positive and value == "0":
        raise ValueError("receipt_intent_amount_invalid")
    return value


def _trace_from_parts(
    *,
    event: dict,
    trace_id: str,
    strategy_id: str,
    observation_key: str,
    side: str,
    quantity: str,
    price: str,
    fee: str,
    intent_status: str,
    order_state: str,
    fingerprint: str,
) -> dict:
    if not isinstance(event, dict):
        raise TypeError("receipt_intent_event_required")
    event_id = _identifier(event.get("event_id"), "receipt_intent_event_required")
    message_id = _identifier(event.get("message_id"), "receipt_intent_event_required")
    recipient = _identifier(event.get("recipient_peer_id"), "receipt_intent_event_required")
    sender = _identifier(event.get("sender_peer_id"), "receipt_intent_event_required")
    envelope = _hex64(event.get("envelope_sha256"), "receipt_intent_digest_invalid")
    fingerprint = _hex64(fingerprint, "receipt_intent_fingerprint_invalid")
    trace_id = _identifier(trace_id, "receipt_intent_trace_id_invalid")
    strategy_id = _identifier(strategy_id, "receipt_intent_strategy_invalid")
    # Provider, instrument and payload digest joined by colons. The ingestion
    # bounds are 200 + 64 + 64 plus separators, which is past the receipt-id cap.
    observation_key = _identifier(observation_key, "receipt_intent_observation_invalid", limit=512)
    if side not in _SIDES:
        raise ValueError("receipt_intent_side_invalid")
    if intent_status not in _INTENT_STATUSES:
        raise ValueError("receipt_intent_status_invalid")
    if order_state not in _ORDER_STATES:
        raise ValueError("receipt_intent_order_state_missing")
    # A risk block or hold never reaches the paper OMS, so it cannot carry a
    # submitted/filled order state; only an approved intent may.
    if intent_status != "PAPER_INTENT_APPROVED" and order_state != "not_submitted":
        raise ValueError("receipt_intent_status_state_conflict")
    if sender == recipient:
        raise ValueError("receipt_intent_peer_conflict")
    rust_pid = event.get("rust_pid")
    rust_uid = event.get("rust_uid")
    accepted_at = event.get("accepted_at")
    if type(rust_pid) is not int or rust_pid < 1:
        raise ValueError("receipt_intent_process_invalid")
    if type(rust_uid) is not int or rust_uid < 0:
        raise ValueError("receipt_intent_process_invalid")
    if type(accepted_at) is not int or accepted_at < 0:
        raise ValueError("receipt_intent_process_invalid")
    quantity = _amount(quantity, positive=True)
    price = _amount(price, positive=True)
    fee = _amount(fee, positive=False)
    correlation = ledger_correlation_id(message_id, recipient, envelope)
    intent_id = paper_intent_id(
        event_id=event_id,
        ledger_correlation_id=correlation,
        paper_order_trace_id=trace_id,
        strategy_id=strategy_id,
        observation_key=observation_key,
        side=side,
        quantity=quantity,
        price=price,
        fee=fee,
        intent_status=intent_status,
        order_state=order_state,
    )
    return {
        "schema": TRACE_SCHEMA,
        "event_id": event_id,
        "paper_order_trace_id": trace_id,
        "ledger_correlation_id": correlation,
        "paper_intent_id": intent_id,
        "message_id": message_id,
        "recipient_peer_id": recipient,
        "envelope_sha256": envelope,
        "sender_peer_id": sender,
        "rust_pid": rust_pid,
        "rust_uid": rust_uid,
        "accepted_at": accepted_at,
        "strategy_id": strategy_id,
        "observation_key": observation_key,
        "side": side,
        "quantity": quantity,
        "price": price,
        "fee": fee,
        "intent_status": intent_status,
        "order_state": order_state,
        "fingerprint": fingerprint,
        "live_execution": False,
        "broker_order_submitted": False,
    }


def _public(row: sqlite3.Row) -> dict[str, Any]:
    if row["live_execution"] != 0 or row["broker_order_submitted"] != 0:
        raise ValueError("receipt_intent_trace_corrupt")
    material = {name: row[name] for name in _COLUMNS}
    for name in ("rust_pid", "rust_uid", "accepted_at"):
        if type(material[name]) is not int:
            raise ValueError("receipt_intent_trace_corrupt")
    expected = paper_intent_id(
        event_id=material["event_id"],
        ledger_correlation_id=material["ledger_correlation_id"],
        paper_order_trace_id=material["paper_order_trace_id"],
        strategy_id=material["strategy_id"],
        observation_key=material["observation_key"],
        side=material["side"],
        quantity=material["quantity"],
        price=material["price"],
        fee=material["fee"],
        intent_status=material["intent_status"],
        order_state=material["order_state"],
    )
    correlation = ledger_correlation_id(
        material["message_id"], material["recipient_peer_id"], material["envelope_sha256"]
    )
    if material["paper_intent_id"] != expected or material["ledger_correlation_id"] != correlation:
        raise ValueError("receipt_intent_trace_corrupt")
    # Digests are unkeyed, so a tampered row can recompute them. Re-run the
    # full field validation (identifiers, amounts, side/status/state
    # consistency) and require the stored row to equal the rebuilt trace.
    try:
        rebuilt = _trace_from_parts(
            event={
                "event_id": material["event_id"],
                "message_id": material["message_id"],
                "recipient_peer_id": material["recipient_peer_id"],
                "sender_peer_id": material["sender_peer_id"],
                "envelope_sha256": material["envelope_sha256"],
                "rust_pid": material["rust_pid"],
                "rust_uid": material["rust_uid"],
                "accepted_at": material["accepted_at"],
            },
            trace_id=material["paper_order_trace_id"],
            strategy_id=material["strategy_id"],
            observation_key=material["observation_key"],
            side=material["side"],
            quantity=material["quantity"],
            price=material["price"],
            fee=material["fee"],
            intent_status=material["intent_status"],
            order_state=material["order_state"],
            fingerprint=material["fingerprint"],
        )
    except (TypeError, ValueError) as error:
        raise ValueError("receipt_intent_trace_corrupt") from error
    if any(rebuilt[name] != material[name] for name in _COLUMNS):
        raise ValueError("receipt_intent_trace_corrupt")
    return rebuilt
