"""P&L attribution of the canonical paper book (#395).

One reconciled report by symbol and by strategy: realized P&L, fees,
unrealized price movement (symbol level only -- one position can mix
strategy tags, so unrealized P&L is never split by strategy) and arrival
slippage. Strategy tags and arrival/reference prices are read from the
order decisions journaled in the canonical ledger itself, never from
caller input. A fill with no stored tag is ``strategy_id=None``; a fill
with no stored reference price contributes no slippage and is counted in
the coverage fields instead of being zero-filled, so
``strategy_attributed`` / ``slippage_attributed`` are True only when every
fill is covered. Slippage is diagnostic (positive = adverse versus the
arrival reference); it is already inside the fill price and is not
additional P&L. Symbol rows, strategy rows and account totals must
cross-foot exactly or the report fails closed as a reconciliation break.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from . import paper_execution as ledger


def _bucket() -> dict[str, Any]:
    return {"realized": Fraction(0), "fees": Fraction(0),
            "slippage": Fraction(0), "fills": 0, "slippage_fills": 0}


def paper_book_attribution(as_of: object) -> dict[str, Any]:
    when = ledger._parse_time(as_of)
    if when is None or not isinstance(as_of, str):
        raise ValueError("invalid_attribution_time")
    report: dict[str, Any] = {
        "state": "unavailable",
        "reason": "not_configured",
        "symbols": [],
        "strategies": [],
        "realized_pnl": None,
        "fees": None,
        "unrealized_pnl": None,
        "price_movement": None,
        "slippage": None,
        "fill_count": 0,
        "strategy_tagged_fill_count": 0,
        "slippage_fill_count": 0,
        "strategy_attributed": False,
        "slippage_attributed": False,
        "unrealized_pnl_attributed_by_strategy": False,
        "slippage_is_diagnostic_not_additional_pnl": True,
        "reconciled_to_account": False,
        "book_mutated": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "source": "paper_book",
        "identity": "price_movement = realized_pnl + unrealized_pnl + fees",
        "slippage_convention": "positive cost is adverse versus arrival reference",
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
            exact = ledger._closing_settlement_enabled(conn)
            fills = conn.execute(
                """SELECT client_order_id, symbol, side, quantity, price, fee, realized_pnl
                   FROM paper_exec_fills ORDER BY seq"""
            ).fetchall()
            orders = {
                row["client_order_id"]: row
                for row in conn.execute("SELECT * FROM paper_exec_orders")
            }
            positions = {
                row["symbol"]: (Decimal(row["quantity"]), Decimal(row["average_cost"]))
                for row in conn.execute(
                    "SELECT symbol, quantity, average_cost FROM paper_exec_positions"
                )
            }
            marks = {
                row["symbol"]: row
                for row in conn.execute(
                    "SELECT symbol, price, observed_at FROM paper_exec_marks"
                )
            }
            # Stored strategy tag + server arrival reference per order,
            # resolved inside the same verified snapshot.
            order_context: dict[str, tuple[str | None, str | None]] = {}
            for fill in fills:
                order_id = fill["client_order_id"]
                if order_id in order_context:
                    continue
                order = orders.get(order_id)
                if order is None:
                    report["reason"] = "reconciliation_break"
                    return report
                order_context[order_id] = (
                    ledger._order_strategy(conn, order),
                    ledger._order_reference_price(conn, order),
                )
        finally:
            conn.close()
    by_symbol: dict[str, dict[str, Any]] = {}
    by_strategy: dict[str | None, dict[str, Any]] = {}
    tagged_fills = 0
    for fill in fills:
        strategy, reference = order_context[fill["client_order_id"]]
        if strategy is not None:
            tagged_fills += 1
        slippage = None
        if reference is not None:
            try:
                reference_price = Decimal(reference)
            except InvalidOperation:
                report["reason"] = "reconciliation_break"
                return report
            if not reference_price.is_finite() or reference_price <= 0:
                report["reason"] = "reconciliation_break"
                return report
            quantity = Fraction(Decimal(fill["quantity"]))
            price = Fraction(Decimal(fill["price"]))
            arrival = Fraction(reference_price)
            if fill["side"] == "BUY":
                slippage = (price - arrival) * quantity
            elif fill["side"] == "SELL":
                slippage = (arrival - price) * quantity
            else:
                report["reason"] = "reconciliation_break"
                return report
        for bucket in (
            by_symbol.setdefault(fill["symbol"], _bucket()),
            by_strategy.setdefault(strategy, _bucket()),
        ):
            bucket["realized"] += Fraction(Decimal(fill["realized_pnl"]))
            bucket["fees"] += Fraction(Decimal(fill["fee"]))
            bucket["fills"] += 1
            if slippage is not None:
                bucket["slippage"] += slippage
                bucket["slippage_fills"] += 1
    symbols = sorted(set(by_symbol) | set(positions))
    rows = []
    realized_total = fees_total = unrealized_total = Fraction(0)
    for symbol in symbols:
        quantity, average = positions.get(symbol, (Decimal("0"), Decimal("0")))
        if quantity != 0:
            mark = marks.get(symbol)
            if mark is None or not ledger._fresh(account, mark["observed_at"], as_of):
                report.update(state="incomplete", reason="mark_required")
                return report
            if exact:
                unrealized = Fraction(quantity) * (
                    Fraction(Decimal(mark["price"])) - Fraction(average)
                )
            else:
                unrealized = Fraction(quantity * (Decimal(mark["price"]) - average))
        else:
            unrealized = Fraction(0)
        bucket = by_symbol.get(symbol, _bucket())
        realized, fees = bucket["realized"], bucket["fees"]
        movement = realized + unrealized + fees
        realized_total += realized
        fees_total += fees
        unrealized_total += unrealized
        rows.append({
            "symbol": symbol,
            "realized_pnl": _money(realized),
            "fees": _money(fees),
            "unrealized_pnl": _money(unrealized),
            "price_movement": _money(movement),
            "slippage": _money(bucket["slippage"]) if bucket["slippage_fills"] else None,
            "fills": bucket["fills"],
            "slippage_fill_count": bucket["slippage_fills"],
        })
    strategy_rows = []
    for strategy in sorted(by_strategy, key=lambda tag: (tag is None, tag or "")):
        bucket = by_strategy[strategy]
        strategy_rows.append({
            "strategy_id": strategy,
            "realized_pnl": _money(bucket["realized"]),
            "fees": _money(bucket["fees"]),
            # Gross realized price movement; unrealized stays symbol-level.
            "realized_price_movement": _money(bucket["realized"] + bucket["fees"]),
            "slippage": _money(bucket["slippage"]) if bucket["slippage_fills"] else None,
            "fills": bucket["fills"],
            "slippage_fill_count": bucket["slippage_fills"],
        })
    # Cross-foot every dimension against the others and the account.
    def _sum(buckets, field):
        return sum((b[field] for b in buckets), Fraction(0))

    slippage_fills = int(_sum(by_symbol.values(), "slippage_fills"))
    if (
        not _matches(realized_total, account["realized_pnl"])
        or not _matches(unrealized_total, account["unrealized_pnl"])
        or _sum(by_strategy.values(), "realized") != realized_total
        or _sum(by_strategy.values(), "fees") != fees_total
        or _sum(by_strategy.values(), "slippage") != _sum(by_symbol.values(), "slippage")
        or _sum(by_strategy.values(), "slippage_fills") != slippage_fills
        or _sum(by_strategy.values(), "fills") != len(fills)
    ):
        report["reason"] = "reconciliation_break"
        return report
    report.update({
        "state": "ready",
        "reason": None,
        "symbols": rows,
        "strategies": strategy_rows,
        "realized_pnl": _money(realized_total),
        "fees": _money(fees_total),
        "unrealized_pnl": _money(unrealized_total),
        "price_movement": _money(realized_total + unrealized_total + fees_total),
        "slippage": (
            _money(_sum(by_symbol.values(), "slippage")) if slippage_fills else None
        ),
        "fill_count": len(fills),
        "strategy_tagged_fill_count": tagged_fills,
        "slippage_fill_count": slippage_fills,
        "strategy_attributed": bool(fills) and tagged_fills == len(fills),
        "slippage_attributed": bool(fills) and slippage_fills == len(fills),
        "reconciled_to_account": True,
    })
    return report


def _money(value: Fraction) -> str:
    return ledger._canonical(ledger._finite_decimal(value))


def _matches(value: Fraction, recorded: str) -> bool:
    return ledger._finite_decimal(value) == Decimal(recorded)
