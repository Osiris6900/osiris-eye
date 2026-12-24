"""Surveillance over the canonical paper journal.

Caller-supplied event lists are not accepted. Indicators are review flags,
not findings of misconduct, and they do not enforce anything. A broken audit
or an unreconciled book returns unavailable rather than a clear review.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from . import paper_execution as ledger
from .decimal_safety import bounded_decimal

# Every stored state except transient "new" was a submitted order;
# excluding rejected/expired would dilute the cancel ratio.  A state
# outside this set is corrupt evidence, not an order to silently skip.
_SUBMIT_STATES = frozenset(
    {"accepted", "partially_filled", "filled", "cancelled",
     "rejected", "expired"})
_MIN_SUBMITS = 3
_CANCEL_RATIO = Decimal("0.8")
_BURST_WINDOW = timedelta(seconds=1)
# Journal-size bounds, checked with COUNT(*) before audit verification or
# any fetchall: an oversized journal is unavailable, never a clear review
# computed from a silently truncated prefix.
_MAX_ORDERS = 200_000
_MAX_FILLS = 200_000
_MAX_AUDIT_ROWS = 2_000_000
_MAX_SYMBOL_LEN = 256


def review_paper_journal() -> dict[str, Any]:
    """Read the paper audit and orders. No caller events and no thresholds."""
    report = {
        "state": "unavailable",
        "reason": "not_configured",
        "alerts": [],
        "orders_reviewed": 0,
        "fills_reviewed": 0,
        "finding_type": "review_indicators_not_misconduct_determinations",
        "determination": "review_required",
        "human_review_required": True,
        # The paper journal records no jurisdiction, so this report can
        # never be a jurisdiction-aware legal/compliance clearance.
        "legal_review_required": True,
        "jurisdiction": None,
        "jurisdiction_stated": False,
        # Head of the verified hash-chained audit log this report was
        # computed from, binding the report to its immutable evidence.
        "evidence_audit_seq": None,
        "evidence_audit_head": None,
        "enforcement_action_taken": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "source": "paper_journal",
    }
    try:
        path_ready = True
        ledger._database()
    except ValueError:
        path_ready = False
    if not path_ready:
        return report
    with ledger._lock:
        conn = ledger._connect()
        try:
            conn.execute("BEGIN")
            account = conn.execute("SELECT 1 FROM paper_exec_meta WHERE id=1").fetchone()
            if account is None:
                report["reason"] = "account_not_initialized"
                return report
            counts = {
                table: conn.execute(
                    f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("paper_exec_orders", "paper_exec_fills",
                              "paper_exec_audit")
            }
            if counts["paper_exec_orders"] > _MAX_ORDERS \
                    or counts["paper_exec_fills"] > _MAX_FILLS \
                    or counts["paper_exec_audit"] > _MAX_AUDIT_ROWS:
                report["reason"] = "journal_too_large"
                report["orders_reviewed"] = counts["paper_exec_orders"]
                report["fills_reviewed"] = counts["paper_exec_fills"]
                return report
            try:
                ledger._verify_audit(conn)
            except ValueError:
                report["reason"] = "audit_chain_corrupt"
                return report
            if ledger._reconcile_breaks(conn):
                report["reason"] = "reconciliation_break"
                return report
            orders = conn.execute(
                "SELECT client_order_id, symbol, state, created_at"
                " FROM paper_exec_orders LIMIT ?",
                (_MAX_ORDERS,),
            ).fetchall()
            fills = conn.execute(
                "SELECT symbol, side, quantity, price"
                " FROM paper_exec_fills LIMIT ?",
                (_MAX_FILLS,),
            ).fetchall()
            head = conn.execute(
                "SELECT seq, row_hash FROM paper_exec_audit "
                "ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            if head is not None:
                report["evidence_audit_seq"] = head["seq"]
                report["evidence_audit_head"] = head["row_hash"]
        finally:
            conn.close()
    if any(not _valid_order(row) for row in orders):
        # e.g. a BLOB/empty symbol: corrupt evidence is unavailable, and
        # must never reach sorted() over mixed-type symbols and crash.
        report["reason"] = "invalid_order_record"
        report["orders_reviewed"] = len(orders)
        report["fills_reviewed"] = len(fills)
        return report
    if any(row["state"] not in _SUBMIT_STATES for row in orders):
        report["reason"] = "unknown_order_state"
        report["orders_reviewed"] = len(orders)
        report["fills_reviewed"] = len(fills)
        return report
    if any(not _valid_fill(row) for row in fills):
        report["reason"] = "invalid_fill_record"
        report["orders_reviewed"] = len(orders)
        report["fills_reviewed"] = len(fills)
        return report
    counted = list(orders)
    missing_time = [row for row in counted if ledger._parse_time(row["created_at"]) is None]
    if missing_time:
        report["reason"] = "timestamp_missing"
        report["orders_reviewed"] = len(counted)
        report["fills_reviewed"] = len(fills)
        return report
    alerts = _cancel_alerts(counted) + _burst_alerts(counted) + _round_trip_alerts(fills)
    report.update({
        "state": "reviewed",
        # An empty journal is insufficient evidence, never a clear book.
        "reason": None if counted else "insufficient_evidence",
        "determination": "review_required" if alerts or not counted
        else "no_indicators",
        "alerts": alerts,
        "orders_reviewed": len(counted),
        "fills_reviewed": len(fills),
    })
    return report


def _valid_symbol(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) \
        and len(value) <= _MAX_SYMBOL_LEN


def _valid_order(row) -> bool:
    return _valid_symbol(row["symbol"]) \
        and isinstance(row["client_order_id"], str) \
        and bool(row["client_order_id"].strip()) \
        and len(row["client_order_id"]) <= _MAX_SYMBOL_LEN


def _valid_fill(row) -> bool:
    if row["side"] not in ("BUY", "SELL"):
        return False
    if not _valid_symbol(row["symbol"]):
        return False
    try:
        # bounded_decimal also rejects huge exponents ("1e100000") that a
        # plain Decimal parse would accept as corrupt reviewed volume.
        quantity = bounded_decimal(str(row["quantity"]))
        price = bounded_decimal(str(row["price"]))
        # Decimal("Infinity") > 0 is True: non-finite fills are corrupt
        # evidence, not reviewed volume.
        return quantity.is_finite() and price.is_finite() \
            and quantity > 0 and price > 0
    except (InvalidOperation, ValueError):
        return False


def _cancel_alerts(orders) -> list[dict[str, Any]]:
    alerts = []
    by_symbol: dict[str, list] = defaultdict(list)
    for row in orders:
        by_symbol[row["symbol"]].append(row)
    for symbol, rows in sorted(by_symbol.items()):
        submits = len(rows)
        cancels = sum(row["state"] == "cancelled" for row in rows)
        if submits < _MIN_SUBMITS:
            continue
        ratio = Decimal(cancels) / Decimal(submits)
        if ratio >= _CANCEL_RATIO:
            alerts.append({
                "symbol": symbol,
                "indicator": "high_cancel_to_submit_ratio",
                "submits": submits,
                "cancels": cancels,
                "ratio": format(ratio, "f"),
            })
    return alerts


def _burst_alerts(orders) -> list[dict[str, Any]]:
    alerts = []
    by_symbol: dict[str, list] = defaultdict(list)
    for row in orders:
        by_symbol[row["symbol"]].append(ledger._parse_time(row["created_at"]))
    for symbol, times in sorted(by_symbol.items()):
        ordered = sorted(times)
        if len(ordered) >= _MIN_SUBMITS and any(
            ordered[index + 2] - ordered[index] <= _BURST_WINDOW
            for index in range(len(ordered) - 2)
        ):
            alerts.append({"symbol": symbol, "indicator": "rapid_submit_burst"})
    return alerts


def _round_trip_alerts(fills) -> list[dict[str, Any]]:
    alerts = []
    by_symbol: dict[str, list] = defaultdict(list)
    for row in fills:
        by_symbol[row["symbol"]].append(row)
    for symbol, rows in sorted(by_symbol.items()):
        buys = {(row["price"], row["quantity"]) for row in rows if row["side"] == "BUY"}
        sells = {(row["price"], row["quantity"]) for row in rows if row["side"] == "SELL"}
        # Set intersection, not a quadratic scan over an unbounded journal.
        if buys & sells:
            alerts.append({"symbol": symbol, "indicator": "same_price_round_trip"})
    return alerts
