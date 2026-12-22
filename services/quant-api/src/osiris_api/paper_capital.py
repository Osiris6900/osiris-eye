"""Capital usage of the canonical paper book against its stored limits.

Gross exposure includes marked positions and resting buy orders. Inception
drawdown is the loss of equity from initial cash. The approved budgets are
the account limits. Caller strategy weights are ignored: paper orders have
no strategy tag, so a per-strategy budget is not invented.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from . import paper_execution as ledger


def paper_capital_usage(as_of: object) -> dict[str, Any]:
    when = ledger._parse_time(as_of)
    if when is None or not isinstance(as_of, str):
        raise ValueError("invalid_capital_time")
    report: dict[str, Any] = _blank("not_configured")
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
            try:
                breaks = ledger._reconcile_breaks(conn)
            except (ValueError, InvalidOperation, OverflowError,
                    ArithmeticError, KeyError, TypeError):
                # e.g. a non-numeric stored cash/limit raises
                # InvalidOperation inside reconciliation; that is a
                # corrupt book, not a 500.
                report["reason"] = "corrupt_capital_inputs"
                return report
            if breaks:
                report["reason"] = "reconciliation_break"
                return report
            exact = ledger._closing_settlement_enabled(conn)
            try:
                positions = {}
                for row in conn.execute(
                    "SELECT symbol, quantity, average_cost FROM paper_exec_positions"
                ):
                    quantity = _dec(row["quantity"])
                    average = _dec(row["average_cost"])
                    # A negative holding or cost basis is not a book this
                    # report can price: shorts are not permitted (sells are
                    # limited to holdings), so it is corrupt input, and
                    # abs()-pricing it would publish invented totals.
                    if not isinstance(row["symbol"], str) \
                            or not row["symbol"].strip() \
                            or quantity < 0 or average < 0:
                        raise ValueError("corrupt_position")
                    if quantity != 0:
                        if row["symbol"] in positions:
                            # Duplicate position rows silently overwrote
                            # each other, understating gross exposure.
                            raise ValueError("corrupt_position")
                        positions[row["symbol"]] = (quantity, average)
                marks = {
                    row["symbol"]: row
                    for row in conn.execute(
                        "SELECT symbol, price, observed_at FROM paper_exec_marks"
                    )
                }
                open_buys: dict[str, Fraction] = {}
                open_sell_leaves: dict[str, Decimal] = {}
                for row in conn.execute(
                    """SELECT symbol, side, leaves_quantity, price
                       FROM paper_exec_orders
                       WHERE state IN ('accepted', 'partially_filled')"""
                ):
                    leaves = _dec(row["leaves_quantity"])
                    price = _dec(row["price"])
                    # A non-positive resting-buy price/leaves would subtract
                    # from gross exposure and hide a limit breach.
                    if not isinstance(row["symbol"], str) \
                            or not row["symbol"].strip() \
                            or leaves <= 0 or price <= 0:
                        raise ValueError("corrupt_open_order")
                    if row["side"] == "BUY":
                        notion = Fraction(leaves) * Fraction(price)
                        open_buys[row["symbol"]] = \
                            open_buys.get(row["symbol"], Fraction(0)) + notion
                    elif row["side"] == "SELL":
                        open_sell_leaves[row["symbol"]] = \
                            open_sell_leaves.get(row["symbol"], Decimal(0)) + leaves
                    else:
                        raise ValueError("corrupt_open_order")
                cash = _dec(account["cash"])
                initial = _dec(account["initial_cash"])
                realized = _dec(account["realized_pnl"])
                recorded_unrealized = _dec(account["unrealized_pnl"])
                exposure_limit = _dec(account["max_gross_exposure"])
                position_limit = _dec(account["max_position_notional"])
                loss_limit = _dec(account["max_daily_loss"])
            except (ValueError, InvalidOperation, OverflowError,
                    ArithmeticError, AttributeError, TypeError):
                # Non-numeric / NaN / Infinity stored values used to raise
                # out of the report (500) instead of failing closed.
                report["reason"] = "corrupt_capital_inputs"
                return report
            if exposure_limit <= 0 or position_limit <= 0 or loss_limit < 0:
                report["reason"] = "invalid_stored_limits"
                return report
            for symbol, leaves in open_sell_leaves.items():
                held = positions.get(symbol, (Decimal(0), Decimal(0)))[0]
                if leaves > held:
                    # Committed sells beyond holdings would create a short
                    # this report does not count in gross exposure.
                    report.update(state="incomplete",
                                  reason="resting_sell_exceeds_holdings")
                    return report
        finally:
            conn.close()
    if initial <= 0:
        report["reason"] = "invalid_capital_base"
        return report
    unrealized = Fraction(0)
    market_value = Fraction(0)
    marked_gross = Fraction(0)
    rows = []
    symbols = sorted(set(positions) | set(open_buys))
    for symbol in symbols:
        quantity, average = positions.get(symbol, (Decimal("0"), Decimal("0")))
        reserved = open_buys.get(symbol, Fraction(0))
        if quantity != 0:
            mark = marks.get(symbol)
            if mark is None or not ledger._fresh(account, mark["observed_at"], as_of):
                report.update(state="incomplete", reason="mark_required")
                return report
            try:
                price = _dec(mark["price"])
            except (ValueError, InvalidOperation, OverflowError):
                report.update(state="incomplete", reason="invalid_mark")
                return report
            if price <= 0:
                report.update(state="incomplete", reason="invalid_mark")
                return report
            if exact:
                unrealized += Fraction(quantity) * (Fraction(price) - Fraction(average))
            else:
                unrealized += Fraction(quantity * (price - average))
            market_value += Fraction(quantity) * Fraction(price)
            marked_gross += abs(Fraction(quantity) * Fraction(price))
            inventory = abs(Fraction(quantity) * Fraction(price))
            mark_text = mark["price"]
        else:
            inventory = Fraction(0)
            mark_text = None
        used = inventory + reserved
        rows.append({
            "symbol": symbol,
            "quantity": ledger._canonical(quantity),
            "mark": mark_text,
            "inventory_notional": _money(inventory),
            "open_buy_notional": _money(reserved),
            "position_notional": _money(used),
            "position_limit_breached": used > Fraction(position_limit),
        })
    if not _matches(unrealized, recorded_unrealized):
        report["reason"] = "reconciliation_break"
        return report
    equity = Fraction(cash) + market_value
    expected_equity = Fraction(initial) + Fraction(realized) + Fraction(recorded_unrealized)
    if ledger._finite_decimal(equity) != ledger._finite_decimal(expected_equity):
        report["reason"] = "reconciliation_break"
        return report
    gross = marked_gross + sum(open_buys.values(), Fraction(0))
    adverse = Fraction(realized) + min(unrealized, Fraction(0))
    loss = max(Fraction(0), Fraction(initial) - equity)
    reasons = []
    if adverse <= -Fraction(loss_limit):
        reasons.append("daily_loss_limit_reached")
    if gross > Fraction(exposure_limit):
        reasons.append("exposure_budget_exceeded")
    if any(row["position_limit_breached"] for row in rows):
        reasons.append("max_position_notional_exceeded")
    report.update({
        "state": "ready",
        "reason": None,
        "initial_cash": ledger._canonical(initial),
        "cash": ledger._canonical(cash),
        "equity": _money(equity),
        "realized_pnl": ledger._canonical(realized),
        "unrealized_pnl": ledger._canonical(recorded_unrealized),
        "gross_exposure": _money(gross),
        "exposure_limit": ledger._canonical(exposure_limit),
        "exposure_headroom": _money(Fraction(exposure_limit) - gross),
        "loss_limit": ledger._canonical(loss_limit),
        "adverse_pnl": _money(adverse),
        "loss_headroom": _money(Fraction(loss_limit) + adverse),
        "drawdown_from_inception": _money(loss / Fraction(initial)),
        "positions": rows,
        "stop_breached": bool(reasons),
        "stop_reasons": reasons,
    })
    return report


def _blank(reason: str) -> dict[str, Any]:
    return {
        "state": "unavailable",
        "reason": reason,
        "initial_cash": None,
        "cash": None,
        "equity": None,
        "realized_pnl": None,
        "unrealized_pnl": None,
        "gross_exposure": None,
        "exposure_limit": None,
        "exposure_headroom": None,
        "loss_limit": None,
        "adverse_pnl": None,
        "loss_headroom": None,
        "drawdown_from_inception": None,
        "positions": [],
        "stop_breached": None,
        "stop_reasons": [],
        "strategy_budgets_enforced": False,
        "caller_allocation_used": False,
        "daily_loss_basis": ledger.DAILY_LOSS_BASIS,
        "book_mutated": False,
        "live_execution": False,
        "source": "paper_book",
    }


def _money(value: Fraction) -> str:
    return ledger._canonical(ledger._finite_decimal(value))


def _matches(value: Fraction, recorded: Decimal) -> bool:
    return ledger._finite_decimal(value) == recorded


def _dec(value: object) -> Decimal:
    number = Decimal(value)  # type: ignore[arg-type]
    if not number.is_finite():
        raise ValueError("non_finite_capital_input")
    return number
