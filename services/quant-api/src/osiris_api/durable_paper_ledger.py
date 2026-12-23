"""SQLite-backed, idempotent synthetic fills; no broker connectivity.

Paper-only accounting uses Decimal and a single serialized write transaction.
Long-only, fully funded BUY/SELL; mark-to-market is explicitly unrealized.

This is the *legacy* synthetic ledger (#364). Once the canonical execution
ledger is configured it is retained separately and frozen: writes refuse, and
reads are read-only and replay-verified. No historical fill is ever merged
into the canonical account from here; that requires the explicit, separately
authorized migration in ``legacy_paper_import``.
"""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from .decimal_safety import bounded_decimal
from .paper_kill_switch import paper_kill_switch_explicitly_engaged
from .paper_ledger_writer_lease import (
    acquire_writer_lease,
    assert_fencing_token,
    release_writer_lease,
)
from .paper_ledger_paths import (
    CANONICAL_TABLES,
    LEGACY_TABLES,
    assert_ledgers_distinct,
    execution_database_path,
    legacy_database_path,
    table_names,
)

router = APIRouter()
_lock = Lock()


def _require_research_read(request: Request) -> dict:
    """Control-plane RBAC principal for ``research-read`` (fail closed).

    Mirrors ``paper_pipeline_status`` (#809): these GETs expose paper
    cash, positions, P&L and reconciliation state, so the shared
    ``OSIRIS_API_TOKEN`` (no notion of roles) must not unlock them.
    Imported lazily to avoid coupling routers at import time.
    ``principal`` raises 503 when RBAC is unconfigured, 401 for a
    missing/invalid credential (including the shared API token), and
    403 for a role without the scope (viewer has only ``read``).
    ``main.py`` exempts these exact GET paths from the shared-token
    middleware so this stronger check is the single gate. Paper-only:
    no route here submits orders or authorizes live trading.
    """
    from .control_plane.api import database, principal

    return principal(request, database(), "research-read")


def _number(value: Any, *, positive: bool = False) -> Decimal:
    number = bounded_decimal(value, allow_float=True)
    if (positive and number <= 0) or (not positive and number < 0):
        raise ValueError("invalid_number")
    return number


def _database() -> str:
    path = legacy_database_path()
    if path == ":memory:":
        raise ValueError("paper_ledger_requires_durable_file")
    assert_ledgers_distinct()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def _assert_not_frozen() -> None:
    """Legacy history is archive-only once the canonical ledger is configured.

    Allowing new synthetic fills after the transition would silently diverge
    the retained history from any inventory taken for the #364 import
    decision, and would let a second funded account keep trading on paper
    beside the canonical one.
    """
    if execution_database_path().strip():
        raise ValueError("legacy_ledger_frozen_canonical_configured")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_database(), timeout=15)
    conn.row_factory = sqlite3.Row
    if table_names(conn) & CANONICAL_TABLES:
        conn.close()
        raise ValueError("canonical_ledger_file_refused")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_account (
        id INTEGER PRIMARY KEY CHECK(id=1), cash TEXT NOT NULL,
        realized_pnl TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_positions (
        symbol TEXT PRIMARY KEY, quantity TEXT NOT NULL, average_cost TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_legacy_origin (
        id INTEGER PRIMARY KEY CHECK(id=1), initial_cash TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_fills (
        key TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL,
        quantity TEXT NOT NULL, price TEXT NOT NULL, fee TEXT NOT NULL,
        realized_pnl TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    conn.commit()
    return conn


def initialize_account(initial_cash: Any) -> dict:
    cash = _number(initial_cash, positive=True)
    _assert_not_frozen()
    lease = acquire_writer_lease(_database())
    try:
        return _initialize_account_locked(cash, lease)
    finally:
        release_writer_lease(_database(), lease)


def _initialize_account_locked(cash, lease) -> dict:
    with _lock, _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert_fencing_token(conn, lease)
        if conn.execute("SELECT 1 FROM paper_account WHERE id=1").fetchone():
            raise ValueError("account_already_initialized")
        conn.execute("INSERT INTO paper_account VALUES (1, ?, '0')", (str(cash),))
        # Record the origin so later replay can authenticate cash, not just
        # derive an implied initial that would absorb a cash tamper (#364).
        conn.execute(
            "INSERT INTO paper_legacy_origin VALUES (1, ?) "
            "ON CONFLICT(id) DO NOTHING", (str(cash),))
    return {"cash": str(cash), "mode": "synthetic-paper-only"}


def _clock_allows_orders() -> bool:
    """Same degraded-clock halt as canonical paper execution.

    An unreadable clock-health reading fails closed, exactly as on the
    submit/fill/authorize/depth paths, instead of letting synthetic
    fills keep writing history stamped by an untrusted clock.
    """
    try:
        from .control_plane.clock import current_clock_health

        health = current_clock_health()
    except Exception:  # noqa: BLE001 - an unreadable clock must fail closed
        return False
    return (
        isinstance(health, dict)
        and health.get("status") == "healthy"
        and health.get("orders_fail_closed") is False
    )


def _fill_stamp() -> str:
    """Fill time from the unified server clock, not SQLite's clock.

    Stored in the legacy ``YYYY-MM-DD HH:MM:SS`` UTC format so replay
    verification and the #364 import keep reading existing history
    unchanged. ``server_receive_time`` rejects a naive/invalid clock,
    so a broken clock raises here, before any write.
    """
    from .control_plane.clock import server_receive_time

    return server_receive_time().strftime("%Y-%m-%d %H:%M:%S")


def synthetic_fill(key: str, symbol: str, side: str, quantity: Any, price: Any,
                   fee: Any = "0") -> dict:
    # Same explicit operator kill switch as paper execution: this ledger
    # has no persisted account switch, so without this check an engaged
    # OSIRIS_PAPER_KILL_SWITCH still allowed synthetic fills here.
    if paper_kill_switch_explicitly_engaged():
        raise ValueError("kill_switch_active")
    if not _clock_allows_orders():
        raise ValueError("clock_degraded")
    if not isinstance(key, str) or not 1 <= len(key.strip()) <= 128:
        raise ValueError("invalid_idempotency_key")
    if not isinstance(symbol, str) or not 1 <= len(symbol.strip()) <= 64:
        raise ValueError("invalid_symbol")
    if not isinstance(side, str):
        raise ValueError("invalid_side")
    key, symbol, side = key.strip(), symbol.strip().upper(), side.upper()
    if side not in ("BUY", "SELL"):
        raise ValueError("invalid_side")
    qty, px, cost = _number(quantity, positive=True), _number(price, positive=True), _number(fee)
    if not symbol.isascii() or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:/-" for ch in symbol):
        raise ValueError("invalid_symbol")
    _assert_not_frozen()
    stamp = _fill_stamp()
    # Single-writer authority: exactly one process holds the lease; a
    # concurrent writer is refused and a stale (expired/taken-over)
    # writer is fenced inside the write transaction below.
    lease = acquire_writer_lease(_database())
    try:
        return _synthetic_fill_locked(key, symbol, side, qty, px, cost, lease, stamp)
    finally:
        release_writer_lease(_database(), lease)


def _synthetic_fill_locked(key, symbol, side, qty, px, cost, lease, stamp) -> dict:
    with _lock, _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert_fencing_token(conn, lease)
        prior = conn.execute("SELECT * FROM paper_fills WHERE key=?", (key,)).fetchone()
        if prior:
            if (prior["symbol"], prior["side"], prior["quantity"], prior["price"], prior["fee"]) != (
                symbol, side, str(qty), str(px), str(cost)
            ):
                raise ValueError("idempotency_key_conflict")
            return {"key": key, "status": "idempotent_replay", "realized_pnl": prior["realized_pnl"]}
        # Fill history must never run backwards: a server clock that has
        # regressed behind the last recorded fill fails closed instead
        # of silently rewriting the order of the retained history.
        last = conn.execute(
            "SELECT created_at FROM paper_fills ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if last is not None:
            if not isinstance(last["created_at"], str) or _FILL_TIME.fullmatch(
                last["created_at"]
            ) is None:
                raise _corrupt("fill_created_at")
            if stamp < last["created_at"]:
                raise ValueError("clock_regression")
        account = conn.execute("SELECT * FROM paper_account WHERE id=1").fetchone()
        if not account:
            raise ValueError("account_not_initialized")
        cash, realized = Decimal(account["cash"]), Decimal(account["realized_pnl"])
        position = conn.execute("SELECT * FROM paper_positions WHERE symbol=?", (symbol,)).fetchone()
        held = Decimal(position["quantity"]) if position else Decimal("0")
        avg = Decimal(position["average_cost"]) if position else Decimal("0")
        if side == "BUY":
            total = qty * px + cost
            if total > cash:
                raise ValueError("insufficient_paper_cash")
            new_qty = held + qty
            new_avg = (held * avg + qty * px + cost) / new_qty
            cash -= total
            delta = Decimal("0")
        else:
            if qty > held:
                raise ValueError("insufficient_paper_position")
            proceeds = qty * px - cost
            if proceeds < 0:
                raise ValueError("fee_exceeds_sell_proceeds")
            cash += proceeds
            delta = qty * (px - avg) - cost
            realized += delta
            new_qty, new_avg = held - qty, avg
        if new_qty:
            conn.execute("""INSERT INTO paper_positions(symbol,quantity,average_cost)
                VALUES (?,?,?) ON CONFLICT(symbol) DO UPDATE SET
                quantity=excluded.quantity, average_cost=excluded.average_cost""",
                (symbol, str(new_qty), str(new_avg)))
        else:
            conn.execute("DELETE FROM paper_positions WHERE symbol=?", (symbol,))
        conn.execute("UPDATE paper_account SET cash=?,realized_pnl=? WHERE id=1",
                     (str(cash), str(realized)))
        conn.execute("""INSERT INTO paper_fills(key,symbol,side,quantity,price,fee,realized_pnl,created_at)
            VALUES(?,?,?,?,?,?,?,?)""",
                     (key, symbol, side, str(qty), str(px), str(cost), str(delta), stamp))
    return {"key": key, "status": "synthetic_fill", "realized_pnl": str(delta)}


_FILL_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
_RECENT_FILL_LIMIT = 20
_SYMBOL_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:/-"
# Legacy arithmetic ran under the default Decimal context; replay uses the
# same context so stored average costs reproduce exactly.
_LEGACY_CONTEXT = Context(prec=28)
_EXPECTED_COLUMNS = {
    "paper_account": ["id", "cash", "realized_pnl"],
    "paper_positions": ["symbol", "quantity", "average_cost"],
    "paper_fills": ["key", "symbol", "side", "quantity", "price", "fee",
                    "realized_pnl", "created_at"],
}


def _corrupt(break_name: str) -> ValueError:
    return ValueError(f"legacy_ledger_corrupt:{break_name}")


def _stored_decimal(value: Any, break_name: str) -> Decimal:
    if not isinstance(value, str):
        raise _corrupt(break_name)
    try:
        return bounded_decimal(value)
    except ValueError:
        raise _corrupt(break_name) from None


def _valid_symbol(symbol: Any) -> bool:
    return (
        isinstance(symbol, str)
        and 1 <= len(symbol) <= 64
        and symbol == symbol.strip().upper()
        and symbol.isascii()
        and all(ch in _SYMBOL_CHARS for ch in symbol)
    )


def verify_legacy_connection(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Replay-verify one legacy ledger; ``None`` when uninitialized.

    Every stored figure must be reproduced from the fill history: positions,
    average costs, realized P&L, each fill's realized delta, and cash (via
    the implied initial cash, which must be positive and fund every buy in
    order). Anything else is corruption and raises ``legacy_ledger_corrupt:*``
    so callers withhold the balances instead of displaying unverified ones.
    """
    tables = table_names(conn)
    if tables & CANONICAL_TABLES:
        raise ValueError("canonical_ledger_file_refused")
    present = tables & LEGACY_TABLES
    if not present:
        return None
    if present != LEGACY_TABLES:
        raise _corrupt("partial_schema")
    for table, columns in _EXPECTED_COLUMNS.items():
        actual = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        if actual != columns:
            raise _corrupt(f"schema:{table}")
    accounts = conn.execute("SELECT * FROM paper_account").fetchall()
    fills = conn.execute("SELECT rowid, * FROM paper_fills ORDER BY rowid").fetchall()
    stored_positions = conn.execute(
        "SELECT * FROM paper_positions ORDER BY symbol"
    ).fetchall()
    if not accounts:
        if fills or stored_positions:
            raise _corrupt("history_without_account")
        return None
    if len(accounts) != 1 or accounts[0]["id"] != 1:
        raise _corrupt("account_inventory")
    account = accounts[0]
    cash = _stored_decimal(account["cash"], "cash")
    realized = _stored_decimal(account["realized_pnl"], "realized_pnl")
    if cash < 0:
        raise _corrupt("cash")
    parsed_fills: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for row in fills:
        key, symbol, side = row["key"], row["symbol"], row["side"]
        if not isinstance(key, str) or not 1 <= len(key.strip()) <= 128 or key in seen_keys:
            raise _corrupt("fill_key")
        seen_keys.add(key)
        if not _valid_symbol(symbol) or side not in ("BUY", "SELL"):
            raise _corrupt("fill_identity")
        qty = _stored_decimal(row["quantity"], "fill_quantity")
        price = _stored_decimal(row["price"], "fill_price")
        fee = _stored_decimal(row["fee"], "fill_fee")
        delta = _stored_decimal(row["realized_pnl"], "fill_realized_pnl")
        if qty <= 0 or price <= 0 or fee < 0:
            raise _corrupt("fill_economics")
        created = row["created_at"]
        if not isinstance(created, str) or _FILL_TIME.fullmatch(created) is None:
            raise _corrupt("fill_created_at")
        try:
            datetime.strptime(created, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            raise _corrupt("fill_created_at") from None
        parsed_fills.append({
            "key": key, "symbol": symbol, "side": side, "quantity": qty,
            "price": price, "fee": fee, "realized_pnl": delta,
            "created_at": created,
        })
    # Implied initial cash from exact cash flows; the legacy account was
    # initialized with a positive amount and every buy was fully funded.
    implied = Fraction(cash)
    for fill in parsed_fills:
        notional = Fraction(fill["quantity"]) * Fraction(fill["price"])
        if fill["side"] == "BUY":
            implied += notional + Fraction(fill["fee"])
        else:
            implied -= notional - Fraction(fill["fee"])
    if implied <= 0:
        raise _corrupt("implied_initial_cash")
    with localcontext(_LEGACY_CONTEXT):
        initial = Decimal(implied.numerator) / Decimal(implied.denominator)
        replay_cash, replay_realized = initial, Decimal("0")
        positions: dict[str, tuple[Decimal, Decimal]] = {}
        for fill in parsed_fills:
            held, avg = positions.get(fill["symbol"], (Decimal("0"), Decimal("0")))
            qty, price, fee = fill["quantity"], fill["price"], fill["fee"]
            if fill["side"] == "BUY":
                total = qty * price + fee
                if total > replay_cash:
                    raise _corrupt("unfunded_buy")
                new_qty = held + qty
                new_avg = (held * avg + qty * price + fee) / new_qty
                replay_cash -= total
                delta = Decimal("0")
            else:
                if qty > held:
                    raise _corrupt("oversell")
                proceeds = qty * price - fee
                if proceeds < 0:
                    raise _corrupt("fee_exceeds_sell_proceeds")
                replay_cash += proceeds
                delta = qty * (price - avg) - fee
                replay_realized += delta
                new_qty, new_avg = held - qty, avg
            if delta != fill["realized_pnl"]:
                raise _corrupt("fill_realized_pnl")
            if new_qty:
                positions[fill["symbol"]] = (new_qty, new_avg)
            else:
                positions.pop(fill["symbol"], None)
    if replay_cash != cash:
        raise _corrupt("cash")
    warnings: list[str] = []
    if "paper_legacy_origin" in tables:
        origin_columns = [
            row[1] for row in conn.execute("PRAGMA table_info(paper_legacy_origin)")
        ]
        if origin_columns != ["id", "initial_cash"]:
            raise _corrupt("schema:paper_legacy_origin")
        origins = conn.execute("SELECT * FROM paper_legacy_origin").fetchall()
    else:
        origins = []
    if len(origins) == 1 and origins[0]["id"] == 1:
        recorded = _stored_decimal(origins[0]["initial_cash"], "initial_cash")
        if recorded != initial:
            raise _corrupt("cash")
    elif origins:
        raise _corrupt("origin_inventory")
    else:
        # Pre-origin history: positions/realized/fills replay exactly, but
        # cash rests on the implied initial and cannot be authenticated.
        warnings.append("initial_cash_unrecorded")
    if replay_realized != realized:
        raise _corrupt("realized_pnl")
    stored: dict[str, tuple[Decimal, Decimal]] = {}
    for row in stored_positions:
        if not _valid_symbol(row["symbol"]) or row["symbol"] in stored:
            raise _corrupt("position_identity")
        qty = _stored_decimal(row["quantity"], "position_quantity")
        avg = _stored_decimal(row["average_cost"], "position_average_cost")
        if qty <= 0 or avg <= 0:
            raise _corrupt("position_economics")
        stored[row["symbol"]] = (qty, avg)
    if stored != positions:
        raise _corrupt("positions")
    return {
        "cash": cash,
        "realized_pnl": realized,
        "implied_initial_cash": initial,
        "positions": [
            {"symbol": symbol, "quantity": qty, "average_cost": avg}
            for symbol, (qty, avg) in sorted(positions.items())
        ],
        "fills": parsed_fills,
        "warnings": warnings,
    }


def read_verified_legacy(path: str) -> dict[str, Any] | None:
    """Read-only, replay-verified legacy state from an explicit file path.

    Never creates the file or any table. Used by the snapshot view and by the
    gated legacy-import planner.
    """
    target = Path(path).expanduser()
    if not target.is_file():
        return None
    conn = sqlite3.connect(
        target.resolve().as_uri() + "?mode=ro", uri=True, timeout=15,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        return verify_legacy_connection(conn)
    except sqlite3.Error as exc:
        raise _corrupt("unreadable") from exc
    finally:
        conn.close()


def snapshot(marks: dict[str, Any] | None = None) -> dict:
    """Read-only verified snapshot; creates no file, table or account."""
    marks = marks or {}
    path = legacy_database_path()
    if path == ":memory:":
        raise ValueError("paper_ledger_requires_durable_file")
    assert_ledgers_distinct()
    state = read_verified_legacy(path)
    if state is None:
        return {
            "initialized": False, "mode": "synthetic-paper-only", "positions": [],
            "cash": None, "pnl": None, "recent_fills": [], "fill_count": 0,
            "market_value": None,
            "reconciliation": {"passed": False, "breaks": ["account_not_initialized"]},
        }
    positions, unrealized, market_value = [], Decimal("0"), Decimal("0")
    for row in state["positions"]:
        qty, avg = row["quantity"], row["average_cost"]
        mark = _number(marks[row["symbol"]], positive=True) if row["symbol"] in marks else None
        if mark is not None:
            unrealized += qty * (mark - avg)
            market_value += qty * mark
        positions.append({"symbol": row["symbol"], "quantity": str(qty),
                          "average_cost": str(avg),
                          "mark": str(mark) if mark is not None else None})
    recent = [{
        "symbol": fill["symbol"], "side": fill["side"],
        "quantity": str(fill["quantity"]), "price": str(fill["price"]),
        "fee": str(fill["fee"]), "realized_pnl": str(fill["realized_pnl"]),
        "created_at": fill["created_at"].replace(" ", "T") + "Z",
    } for fill in reversed(state["fills"][-_RECENT_FILL_LIMIT:])]
    marks_complete = all(position["mark"] is not None for position in positions)
    return {"initialized": True, "mode": "synthetic-paper-only",
            "cash": str(state["cash"]),
            "positions": positions, "fill_count": len(state["fills"]),
            "recent_fills": recent,
            "market_value": str(market_value) if marks_complete else None,
            "reconciliation": {"passed": True, "breaks": [],
                               "warnings": state["warnings"]},
            "pnl": {"realized": str(state["realized_pnl"]),
                    "unrealized": str(unrealized) if marks_complete else None,
                    "equity": str(state["cash"] + market_value)
                              if marks_complete else None}}


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/paper/ledger/initialize")
def api_initialize(p: dict = Body(...)):
    # Creating a legacy account over HTTP is a synthetic-history write, so it
    # carries the same explicit enablement as synthetic fills. Without it an
    # API caller could fabricate the very history the #364 decision reviews.
    if os.getenv("OSIRIS_ENABLE_SYNTHETIC_FILLS") != "1":
        raise HTTPException(status_code=403, detail="synthetic_fills_disabled")
    return _guard(initialize_account, p.get("initial_cash"))


@router.post("/paper/ledger/synthetic-fill")
def api_synthetic_fill(p: dict = Body(...)):
    if os.getenv("OSIRIS_ENABLE_SYNTHETIC_FILLS") != "1":
        raise HTTPException(status_code=403, detail="synthetic_fills_disabled")
    # Same caller-clock rejection as canonical paper execution: the fill
    # stamp comes from the unified server clock, never from the caller.
    from .control_plane.clock import CALLER_CLOCK_FIELDS

    if isinstance(p, dict) and any(name in p for name in CALLER_CLOCK_FIELDS):
        raise HTTPException(status_code=422, detail="caller_clock_rejected")
    return _guard(synthetic_fill, p.get("key"), p.get("symbol"), p.get("side", ""),
                  p.get("quantity"), p.get("price"), p.get("fee", "0"))


@router.get("/paper/ledger/snapshot")
def api_snapshot(actor=Depends(_require_research_read)):
    return _guard(snapshot)
