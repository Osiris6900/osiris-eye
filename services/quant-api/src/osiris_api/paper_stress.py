"""Stress the canonical paper book. Positions come from the book.

The caller supplies a price shock, not a replacement portfolio. The book is
not written. A stale or missing mark fails closed instead of inventing a P&L.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from fractions import Fraction
from typing import Any

from . import paper_execution as ledger
from .decimal_safety import bounded_decimal

# Resource bounds: shock scope and book size are refused before any
# Decimal -> Fraction conversion, so a huge exponent or scope cannot
# materialize an unbounded rational. Paper-only either way.
_MAX_SHOCKS = 10_000
_MAX_SYMBOL_LEN = 128
_MAX_BOOK_ROWS = 100_000


def _loss_limit(loss_limit: object) -> Decimal | None:
    if loss_limit is None:
        return None
    if isinstance(loss_limit, bool) or not isinstance(loss_limit, str):
        raise ValueError("invalid_stress_loss_limit")
    try:
        # bounded_decimal caps digits/exponent before Fraction(limit) or
        # canonical formatting can expand e.g. "1e100000".
        number = bounded_decimal(loss_limit)
    except ValueError as exc:
        raise ValueError("invalid_stress_loss_limit") from exc
    if not number.is_finite() or number < 0:
        raise ValueError("invalid_stress_loss_limit")
    return number


def stress_paper_book(as_of: object, shocks: object,
                      loss_limit: object = None) -> dict[str, Any]:
    when = ledger._parse_time(as_of)
    if when is None or not isinstance(as_of, str):
        raise ValueError("invalid_stress_time")
    parsed = _shocks(shocks)
    limit = _loss_limit(loss_limit)
    # Reproducibility binding: the exact inputs this report was computed
    # from, so a reviewer can re-run and compare digests (#388).
    digest = hashlib.sha256(json.dumps({
        "as_of": as_of,
        "shocks": {s: ledger._canonical(parsed[s]) for s in sorted(parsed)},
        "loss_limit": None if limit is None else ledger._canonical(limit),
    }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    report = {
        "state": "unavailable",
        "reason": "not_configured",
        "positions": [],
        "held_count": None,
        "current_unrealized_pnl": None,
        "stressed_unrealized_pnl": None,
        "pnl_change": None,
        "loss_limit": None if limit is None else ledger._canonical(limit),
        # Unknown until the book is readable: never report "no breach"
        # for a book that could not be stressed.
        "breach": None,
        "breach_evaluable": False,
        "input_digest": digest,
        "book_mutated": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }
    try:
        ledger._database()
    except ValueError:
        return report
    with ledger._lock:
        conn = ledger._connect()
        try:
            conn.execute("BEGIN")
            account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
            if account is None:
                report["reason"] = "account_not_initialized"
                return report
            try:
                ledger._verify_audit(conn)
            except ValueError:
                report["reason"] = "audit_chain_corrupt"
                return report
            if ledger._reconcile_breaks(conn):
                report["reason"] = "reconciliation_break"
                return report
            positions = conn.execute(
                "SELECT symbol, quantity, average_cost FROM paper_exec_positions"
                " ORDER BY symbol LIMIT ?",
                (_MAX_BOOK_ROWS + 1,),
            ).fetchall()
            mark_rows = conn.execute(
                "SELECT symbol, price, observed_at FROM paper_exec_marks LIMIT ?",
                (_MAX_BOOK_ROWS + 1,),
            ).fetchall()
        finally:
            conn.close()
    if len(positions) > _MAX_BOOK_ROWS or len(mark_rows) > _MAX_BOOK_ROWS:
        report["reason"] = "book_too_large"
        return report
    marks = {row["symbol"]: row for row in mark_rows}
    try:
        held = [
            row for row in positions
            if bounded_decimal(str(row["quantity"])) != 0
        ]
    except ValueError:
        # A corrupt stored quantity is unavailable evidence, not a crash
        # and never a stressed total.
        report["reason"] = "corrupt_position_record"
        return report
    if any(not isinstance(row["symbol"], str) or not row["symbol"].strip()
           or len(row["symbol"]) > _MAX_SYMBOL_LEN for row in held):
        report["reason"] = "corrupt_position_record"
        return report
    _scope(parsed, {row["symbol"] for row in held})
    rows = []
    current = Fraction(0)
    stressed = Fraction(0)
    for row in held:
        symbol = row["symbol"]
        mark = marks.get(symbol)
        shock = parsed["*"] if "*" in parsed else parsed[symbol]
        if mark is None or not ledger._fresh(account, mark["observed_at"], as_of):
            report.update(state="incomplete", reason="mark_required",
                          positions=[], held_count=len(held))
            return report
        try:
            qty = Fraction(bounded_decimal(str(row["quantity"])))
            average = Fraction(bounded_decimal(str(row["average_cost"])))
            price = Fraction(bounded_decimal(str(mark["price"])))
        except ValueError:
            report.update(state="unavailable",
                          reason="corrupt_position_record",
                          positions=[], held_count=len(held))
            return report
        shocked = ledger._finite_decimal(price * (1 + Fraction(shock)))
        if shocked <= 0:
            raise ValueError("invalid_stress_shock")
        now_pnl = qty * (price - average)
        next_pnl = qty * (Fraction(shocked) - average)
        current += now_pnl
        stressed += next_pnl
        rows.append({
            "symbol": symbol,
            "quantity": row["quantity"],
            "mark": mark["price"],
            "shock": ledger._canonical(shock),
            "shocked_mark": ledger._canonical(shocked),
            "current_unrealized_pnl": ledger._canonical(ledger._finite_decimal(now_pnl)),
            "stressed_unrealized_pnl": ledger._canonical(ledger._finite_decimal(next_pnl)),
        })
    change = stressed - current
    report.update({
        "state": "ready",
        "reason": None,
        "positions": rows,
        "held_count": len(held),
        "current_unrealized_pnl": ledger._canonical(ledger._finite_decimal(current)),
        "stressed_unrealized_pnl": ledger._canonical(ledger._finite_decimal(stressed)),
        "pnl_change": ledger._canonical(ledger._finite_decimal(change)),
        "breach": None if limit is None else bool(change < -Fraction(limit)),
        "breach_evaluable": limit is not None,
    })
    return report


def _shocks(shocks: object) -> dict[str, Decimal]:
    if not isinstance(shocks, dict) or not shocks \
            or len(shocks) > _MAX_SHOCKS:
        raise ValueError("invalid_stress_shocks")
    parsed = {}
    for symbol, value in shocks.items():
        if not isinstance(symbol, str) or not symbol.strip() \
                or len(symbol.strip()) > _MAX_SYMBOL_LEN:
            raise ValueError("invalid_stress_shocks")
        if isinstance(value, bool) or not isinstance(value, str):
            raise ValueError("invalid_stress_shock")
        try:
            # Cap digits/exponent here: Fraction(shock) downstream must
            # never see "1e-100000" and build a 100k-digit denominator.
            number = bounded_decimal(value)
        except ValueError as exc:
            raise ValueError("invalid_stress_shock") from exc
        if not number.is_finite() or number <= -1 or number > 5:
            raise ValueError("invalid_stress_shock")
        key = symbol.strip().upper()
        if key in parsed:
            # {"btc": .., "BTC": ..} must not silently keep the last shock.
            raise ValueError("duplicate_stress_shock")
        parsed[key] = number
    if "*" in parsed and len(parsed) != 1:
        raise ValueError("mixed_stress_scope")
    return parsed


def _scope(shocks: dict[str, Decimal], held: set[str]) -> None:
    if "*" in shocks:
        return
    unknown = set(shocks) - held
    if unknown:
        raise ValueError("shock_for_unheld_symbol")
    if held - set(shocks):
        raise ValueError("shock_missing")
