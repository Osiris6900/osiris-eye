"""Durable paper execution. Live broker routing is disabled and not configurable.

Orders are risk-gated, idempotent, and stored in SQLite. A working order can
fill in parts until its day session ends. Each move follows the paper state
machine. A crash before commit leaves the previous state in place. Restart
reads the same cash, positions, P&L, and audit chain. A second writer token
cannot commit while the current lease is unexpired. This is a simulation
ledger, not a production trading system.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import math
import os
import sqlite3
import time as monotonic_clock
from datetime import datetime, time, timedelta, timezone
from decimal import Context, Decimal, Inexact, InvalidOperation, localcontext
from fractions import Fraction
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from .decimal_safety import bounded_decimal, validate_decimal_bounds
from .instrument_master import assess_order
from .market_feed_gate import (
    DEFAULT_MAX_MARK_JUMP_MULTIPLE,
    MarkCursor,
    admit_market_observation,
)
from .paper_authority import (
    assert_paper_authority,
    authority_view,
    ensure_authority_table,
    hold_paper_authority,
)
from .paper_ledger_paths import LEGACY_TABLES, assert_ledgers_distinct, table_names
from .paper_event_bus import (
    PaperEventBus,
    dispatch_committed,
    stage_journal_event,
    take_pending,
)
from .paper_kill_switch import (
    effective_paper_kill_switch,
    paper_kill_switch_explicitly_engaged,
)
from .risk import RiskLimits, bind_paper_clock_gate, check_execution, reset_paper_clock_gate
from .rust_exact_risk import max_deviation_bps, rust_exact_risk_status, rust_exact_risk_veto

_INSTRUMENT_REASONS = frozenset({
    "unknown_instrument",
    "instrument_inactive",
    "instrument_not_yet_effective",
    "invalid_tick_size",
    "invalid_lot_size",
    "ambiguous_instrument",
    "outside_trading_hours",
    "trading_hours_unspecified",
    "trading_hours_unavailable",
    "exchange_closed",
    "instrument_halted",
    "instrument_halt_unspecified",
    "exchange_holiday",
    "exchange_calendar_out_of_range",
    "exchange_calendar_unavailable",
})


def instrument_decision(symbol, *, price=None, quantity=None, as_of=None):
    """Read the seeded master. Callers on the paper path pass exact decimals."""
    return assess_order(
        symbol, price=price, quantity=quantity,
        as_of=as_of if isinstance(as_of, str) else None,
    )


def _instrument_audit_fields(decision: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    version = decision.get("catalog_version")
    if isinstance(version, str) and version:
        fields["instrument_master_version"] = version
    for key in ("instrument_id", "instrument_version"):
        value = decision.get(key)
        if isinstance(value, str) and value:
            fields[key] = value
    return fields

# There is no branch that submits a broker order. A true value still refuses.
LIVE_EXECUTION_ENABLED = False


class MarketDataRejected(ValueError):
    """A price failed the paper data-quality gates and must not update a mark."""

    def __init__(self, reason: str, symbol: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.symbol = symbol


class _CommittedRejection(Exception):
    """The rejection audit is already committed. Do not roll it back."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
# Realized P&L plus only negative unrealized P&L. Gains do not offset a loss.
DAILY_LOSS_BASIS = "realized_plus_adverse_unrealized"
# Independent paper-broker book. Decimal strings only; caller floats are not a source.
BROKER_BOOK_SCHEMA = "osiris.paper_broker_book.v1"
BROKER_RECONCILIATION_SCHEMA = "osiris.paper_broker_reconciliation.v1"
# Exact comparison. A break is a difference strictly greater than the tolerance.
BROKER_QUANTITY_TOLERANCE = Decimal("0")
BROKER_CASH_TOLERANCE = Decimal("0")
BROKER_BUYING_POWER_TOLERANCE = Decimal("0")
BROKER_SNAPSHOT_MAX_AGE_SECONDS = Decimal("300")
BROKER_SNAPSHOT_MAX_FUTURE_SKEW_SECONDS = Decimal("60")
# Freshness-budget ceilings, matching paper_observation_bridge: an
# unbounded stored budget (``1e1000`` seconds becomes float ``inf``)
# would declare every stale mark fresh and disable the stale check.
MAX_MARKET_AGE_SECONDS = Decimal("86400")
MAX_FUTURE_SKEW_SECONDS = Decimal("3600")
# In-process budget for one pre-trade decision. There is no separate risk process.
_PRETRADE_TIMEOUT_SECONDS = 5.0
PRETRADE_RISK_EVENT = "pretrade_risk_decision"

# Paper-only lifecycle. "new" is transient and is never stored.
# Resting orders are day orders. "expired" is terminal and cannot fill again.
ORDER_STATES = (
    "new", "accepted", "partially_filled", "filled", "cancelled", "rejected", "expired",
)
OPEN_ORDER_STATES = frozenset({"accepted", "partially_filled"})
JOURNAL_SCHEMA = "osiris.paper_order_journal.v2"
CLOSING_SETTLEMENT_MODEL = "closing-cash-conservation-v1"
_JOURNAL_POLICY_FIELDS = (
    "max_order_notional", "max_position_notional", "max_daily_loss", "max_gross_exposure",
    "max_market_age_seconds", "max_future_skew_seconds",
)
_ORDER_TRANSITIONS = {
    "new": frozenset({"accepted", "rejected"}),
    "accepted": frozenset({"partially_filled", "filled", "cancelled", "expired"}),
    "partially_filled": frozenset({"partially_filled", "filled", "cancelled", "expired"}),
    "filled": frozenset(),
    "cancelled": frozenset(),
    "rejected": frozenset(),
    "expired": frozenset(),
}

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


_PROVENANCE_EVENTS = frozenset({
    "order_decided", "fill_recorded", "fill_rejected", "mark_to_market",
})
_PROVENANCE_FIELDS = (
    "source_event_time", "server_receive_time", "clock_source_id",
    "clock_offset_ms", "clock_uncertainty_ms", "trusted", "flag", "causes",
)
_attached_provenance: contextvars.ContextVar = contextvars.ContextVar(
    "osiris_attached_provenance", default=None,
)


def order_transition(current: str, target: str) -> str:
    """Return ``target`` when the paper-order move is legal.

    This does not submit a broker order. Illegal moves raise
    ``invalid_order_transition``.
    """
    if target not in _ORDER_TRANSITIONS.get(current, frozenset()):
        raise ValueError("invalid_order_transition")
    return target


def _audit_live_refusal() -> None:
    """Record a refusal when an account exists. Never enables a broker path."""
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB")
    if not path or path == ":memory:":
        return
    try:
        assert_ledgers_distinct()
    except ValueError:
        return
    with _lock:
        conn = None
        try:
            # Refusal logging must never initialize/migrate a ledger or create
            # a missing file. mode=rw also closes the existence-check race.
            conn = sqlite3.connect(
                Path(path).resolve().as_uri() + "?mode=rw", uri=True,
                timeout=15, isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM paper_exec_meta WHERE id=1").fetchone() is None:
                _rollback(conn)
                return
            hold_paper_authority(conn)
            _verify_audit(conn)
            if _reconcile_breaks(conn):
                _rollback(conn)
                return
            _append_audit(conn, "live_execution_refused", None, {
                "live_execution": False, "broker_order_submitted": False,
            })
            _commit(conn)
        except Exception:
            if conn is not None:
                try:
                    _rollback(conn)
                except sqlite3.Error:
                    pass
        finally:
            if conn is not None:
                conn.close()


def _refuse_live(live_execution: object) -> None:
    if (
        LIVE_EXECUTION_ENABLED is not False
        or live_execution is not False
        or os.getenv("OSIRIS_ENABLE_LIVE_EXECUTION")
    ):
        _audit_live_refusal()
        raise ValueError("live_execution_disabled")


def _database() -> str:
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB")
    if not path or path == ":memory:":
        raise ValueError("paper_execution_db_not_configured")
    # #364: the canonical and legacy ledgers are separate accounts and must
    # never share one file; aliasing would silently co-mingle both histories.
    assert_ledgers_distinct()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def _number(value: Any, *, positive: bool = False) -> Decimal:
    number = bounded_decimal(value)
    if (positive and number <= 0) or number < 0:
        raise ValueError("invalid_number")
    return number


def _ledger_decimal(number: Decimal) -> Decimal:
    # Aggregate balances can contain more digits than any one accepted input:
    # 1000 - 1e-300 must remain exact. External values still enter via _number.
    parts = number.as_tuple()
    if (not number.is_finite() or len(parts.digits) > 4096
            or abs(parts.exponent) > 2000
            or max(number.adjusted() + 1, 1) + max(-parts.exponent, 0) > 8190):
        raise ValueError("decimal_precision_out_of_range")
    return number


def _canonical(number: Decimal) -> str:
    text = format(_ledger_decimal(number), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _as_float(number: Decimal) -> float:
    value = float(number)
    if not math.isfinite(value):
        raise ValueError("invalid_numeric_input")
    return value


def _risk_exposures_as_floats(side, qty, price, position, gross):
    position_float, gross_float = _as_float(position), _as_float(gross)
    if side == "SELL":
        # The independent float gate multiplies the float quantity and price.
        # Give a proven covered exit a consistent representation: converting
        # the exact held notional separately can be one ULP smaller. The
        # Decimal veto and reserved-share checks still enforce actual coverage;
        # no rejected risk decision is overridden.
        exact_notional = Fraction(qty) * Fraction(price)
        float_notional = _as_float(qty) * _as_float(price)
        if exact_notional <= position:
            position_float = max(position_float, float_notional)
        if exact_notional <= gross:
            gross_float = max(gross_float, float_notional)
    return position_float, gross_float


def _canon_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _row_hash(prev: str, seq: int, event: str, client_order_id: str | None, payload: str) -> str:
    material = _canon_json({
        "prev": prev, "seq": seq, "event": event,
        "client_order_id": client_order_id, "payload": payload,
    })
    return hashlib.sha256(material.encode()).hexdigest()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_database(), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    if table_names(conn) & LEGACY_TABLES:
        # Pointing the canonical ledger at a legacy synthetic file must not
        # provision execution tables inside it. Importing that history is
        # the explicit #364 migration decision, never a side effect.
        conn.close()
        raise ValueError("legacy_ledger_file_refused")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_meta (
        id INTEGER PRIMARY KEY CHECK(id=1),
        initial_cash TEXT NOT NULL, cash TEXT NOT NULL, realized_pnl TEXT NOT NULL,
        kill_switch INTEGER NOT NULL,
        max_order_notional TEXT NOT NULL, max_position_notional TEXT NOT NULL,
        max_daily_loss TEXT NOT NULL, max_gross_exposure TEXT NOT NULL,
        max_market_age_seconds TEXT NOT NULL, max_future_skew_seconds TEXT NOT NULL,
        unrealized_pnl TEXT NOT NULL DEFAULT '0')""")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_positions (
        symbol TEXT PRIMARY KEY, quantity TEXT NOT NULL, average_cost TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_orders (
        client_order_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL,
        quantity TEXT NOT NULL, price TEXT NOT NULL, fee TEXT NOT NULL,
        status TEXT NOT NULL, reason TEXT NOT NULL, limits_evaluated INTEGER NOT NULL,
        risk_decision_id TEXT NOT NULL, created_at TEXT NOT NULL,
        state TEXT NOT NULL, filled_quantity TEXT NOT NULL, leaves_quantity TEXT NOT NULL,
        execution_mode TEXT NOT NULL, time_in_force TEXT NOT NULL DEFAULT 'day',
        expires_at TEXT NOT NULL DEFAULT '', venue TEXT NOT NULL DEFAULT '')""")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_fills (
        seq INTEGER PRIMARY KEY, client_order_id TEXT NOT NULL,
        client_fill_id TEXT NOT NULL UNIQUE,
        symbol TEXT NOT NULL, side TEXT NOT NULL, quantity TEXT NOT NULL,
        price TEXT NOT NULL, fee TEXT NOT NULL, realized_pnl TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_audit (
        seq INTEGER PRIMARY KEY, client_order_id TEXT, event TEXT NOT NULL,
        payload TEXT NOT NULL, prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_marks (
        symbol TEXT PRIMARY KEY, price TEXT NOT NULL, observed_at TEXT NOT NULL)""")
    ensure_authority_table(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_corporate_applications (
        content_hash TEXT PRIMARY KEY,
        audit_seq INTEGER NOT NULL UNIQUE,
        symbol TEXT NOT NULL,
        action_type TEXT NOT NULL,
        effective_at TEXT NOT NULL,
        payload TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_mark_quality (
        symbol TEXT PRIMARY KEY, source TEXT NOT NULL, sequence INTEGER,
        event_time_ms INTEGER NOT NULL, gap_open INTEGER NOT NULL DEFAULT 0)""")
    _migrate(conn)
    from .paper_broker_reservations import ensure_schema
    ensure_schema(conn)
    from .paper_broker_execution_store import ensure_schema as ensure_execution_evidence
    ensure_execution_evidence(conn)
    return conn


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate(conn: sqlite3.Connection) -> None:
    """Open ledgers written before the order-lifecycle columns."""
    meta = _column_names(conn, "paper_exec_meta")
    if "unrealized_pnl" not in meta:
        conn.execute(
            "ALTER TABLE paper_exec_meta ADD COLUMN unrealized_pnl TEXT NOT NULL DEFAULT '0'"
        )
    orders = _column_names(conn, "paper_exec_orders")
    added_order_columns = False
    for name, ddl in (
        ("state", "state TEXT NOT NULL DEFAULT ''"),
        ("filled_quantity", "filled_quantity TEXT NOT NULL DEFAULT '0'"),
        ("leaves_quantity", "leaves_quantity TEXT NOT NULL DEFAULT '0'"),
        ("execution_mode", "execution_mode TEXT NOT NULL DEFAULT 'immediate'"),
        ("time_in_force", "time_in_force TEXT NOT NULL DEFAULT 'day'"),
        ("expires_at", "expires_at TEXT NOT NULL DEFAULT ''"),
        ("venue", "venue TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in orders:
            conn.execute(f"ALTER TABLE paper_exec_orders ADD COLUMN {ddl}")
            added_order_columns = True
    if added_order_columns:
        conn.execute(
            """UPDATE paper_exec_orders SET
               state = CASE status WHEN 'filled' THEN 'filled' ELSE 'rejected' END,
               filled_quantity = CASE status WHEN 'filled' THEN quantity ELSE '0' END,
               leaves_quantity = '0',
               execution_mode = 'immediate'"""
        )
    fills = _column_names(conn, "paper_exec_fills")
    if "client_fill_id" not in fills:
        conn.execute("""CREATE TABLE paper_exec_fills_v2 (
            seq INTEGER PRIMARY KEY, client_order_id TEXT NOT NULL,
            client_fill_id TEXT NOT NULL UNIQUE,
            symbol TEXT NOT NULL, side TEXT NOT NULL, quantity TEXT NOT NULL,
            price TEXT NOT NULL, fee TEXT NOT NULL, realized_pnl TEXT NOT NULL)""")
        for row in conn.execute("SELECT * FROM paper_exec_fills"):
            conn.execute(
                """INSERT INTO paper_exec_fills_v2(
                    seq, client_order_id, client_fill_id, symbol, side, quantity, price, fee, realized_pnl)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (row["seq"], row["client_order_id"], row["client_order_id"], row["symbol"],
                 row["side"], row["quantity"], row["price"], row["fee"], row["realized_pnl"]),
            )
        conn.execute("DROP TABLE paper_exec_fills")
        conn.execute("ALTER TABLE paper_exec_fills_v2 RENAME TO paper_exec_fills")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_time_provenance (
        symbol TEXT PRIMARY KEY,
        source_event_time TEXT NOT NULL,
        server_receive_time TEXT NOT NULL,
        clock_source_id TEXT NOT NULL,
        clock_offset_ms TEXT,
        clock_uncertainty_ms TEXT)""")


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _column(row: sqlite3.Row, name: str, default: str) -> str:
    return row[name] if name in row.keys() else default


def _normalize_time_in_force(value: object) -> str:
    """Canonical paper orders are day orders, the same rule as the paper broker.

    GTC does not fit this book: nothing here keeps a resting order alive across
    sessions, and the paper broker adapter rejects any time in force but day.
    """
    if value is None:
        return "day"
    if not isinstance(value, str) or value.strip().lower() != "day":
        raise ValueError("invalid_time_in_force")
    return "day"


def _normalize_venue(value: object) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ValueError("invalid_venue")
    venue = value.strip().upper()
    if not venue or len(venue) > 64:
        raise ValueError("invalid_venue")
    return venue


def _utc_day_end(instant: datetime) -> datetime:
    """First instant of the next UTC date. A day order is not fillable then."""
    day = instant.astimezone(timezone.utc).date()
    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=timezone.utc)


def _clock_text(now: object) -> str:
    parsed = _parse_time(now)
    if parsed is None:
        raise ValueError("decision_clock_required")
    return parsed.isoformat()


def _day_session_expiry(now: object, venue: str) -> tuple[str, str | None]:
    """Deadline for a resting day order, or a reason it cannot rest.

    A venue uses the exchange-calendar session that contains the decision
    clock. Without a venue, the deadline is the next UTC midnight of that
    same clock. The deadline is fixed at accept time.
    """
    instant = _parse_time(now)
    if instant is None:
        return "", "decision_clock_required"
    if not venue:
        return _utc_day_end(instant).isoformat(), None
    from .exchange_calendar import ExchangeCalendarStore
    try:
        status = ExchangeCalendarStore().status(
            venue, instant.isoformat(), as_of=instant.isoformat(),
        )
    except (ValueError, OSError, sqlite3.Error):
        return "", "calendar_data_unavailable"
    if status.get("is_open") is True:
        close_text = status.get("session_close")
        close = _parse_time(close_text) if isinstance(close_text, str) else None
        if close is not None and close > instant:
            return close_text, None
    if status.get("calendar_data_available") is True:
        return "", "session_not_open"
    return "", "calendar_data_unavailable"


def _order_expiry_deadline(order: sqlite3.Row) -> datetime | None:
    stored = _parse_time(_column(order, "expires_at", ""))
    if stored is not None:
        return stored
    if _column(order, "time_in_force", "day") != "day" or order["execution_mode"] != "working":
        return None
    created = _parse_time(order["created_at"])
    if created is None:
        return None
    return _utc_day_end(created)


def _resting_day_expired(order: sqlite3.Row, now: object) -> bool:
    if order["state"] not in OPEN_ORDER_STATES:
        return False
    current = _parse_time(now)
    deadline = _order_expiry_deadline(order)
    if current is None or deadline is None:
        return False
    return current >= deadline


def _expire_open_order(conn: sqlite3.Connection, order: sqlite3.Row, *, as_of: str) -> None:
    """Move one open day order to expired and drop its reserved remainder."""
    order_transition(order["state"], "expired")
    conn.execute(
        """UPDATE paper_exec_orders
           SET status='expired', state='expired', leaves_quantity='0'
           WHERE client_order_id=?""",
        (order["client_order_id"],),
    )
    _append_audit(conn, "order_expired", order["client_order_id"], {
        "filled_quantity": order["filled_quantity"],
        "released_quantity": order["leaves_quantity"],
        "time_in_force": _column(order, "time_in_force", "day"),
        "expires_at": _column(order, "expires_at", ""),
        "as_of": as_of,
        "live_execution": False,
        "broker_order_submitted": False,
    })


def _expire_if_due(conn: sqlite3.Connection, order: sqlite3.Row, now: object) -> bool:
    if order["state"] == "expired":
        return True
    if not _resting_day_expired(order, now):
        return False
    _expire_open_order(conn, order, as_of=_clock_text(now))
    return True


def _offset_text(value: object) -> str | None:
    if value is None:
        return None
    return format(float(value), ".6f")


def _remember_event_time(conn, event: str, payload: dict, provenance: dict) -> None:
    if provenance.get("trusted") is not True:
        return
    event_time = provenance.get("source_event_time")
    received = provenance.get("server_receive_time")
    source = provenance.get("clock_source_id")
    if not all(isinstance(value, str) and value for value in (event_time, received, source)):
        return
    if event == "mark_to_market" and isinstance(payload.get("marks"), dict):
        symbols = list(payload["marks"])
    elif event == "fill_recorded" and isinstance(payload.get("symbol"), str):
        symbols = [payload["symbol"]]
    elif (
        event == "order_decided"
        and payload.get("status") in {"filled", "accepted"}
        and isinstance(payload.get("symbol"), str)
    ):
        symbols = [payload["symbol"]]
    else:
        return
    for symbol in symbols:
        conn.execute(
            """INSERT INTO paper_exec_time_provenance(
                symbol, source_event_time, server_receive_time, clock_source_id,
                clock_offset_ms, clock_uncertainty_ms)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(symbol) DO UPDATE SET
                source_event_time=excluded.source_event_time,
                server_receive_time=excluded.server_receive_time,
                clock_source_id=excluded.clock_source_id,
                clock_offset_ms=excluded.clock_offset_ms,
                clock_uncertainty_ms=excluded.clock_uncertainty_ms""",
            (
                symbol, event_time, received, source,
                _offset_text(provenance.get("clock_offset_ms")),
                _offset_text(provenance.get("clock_uncertainty_ms")),
            ),
        )


def _screen_symbol(conn, symbol: str, observed_at: object, now: object, *, injected: bool, depth: bool):
    from .control_plane.clock import (
        FUTURE_TOLERANCE_S,
        MAX_EVENT_RECEIVE_LATENCY_S,
        REGRESSION_TOLERANCE_S,
        assess_timestamp_provenance,
        stamp_identity,
    )
    event = _parse_time(observed_at)
    receive = _parse_time(now)
    if event is None or receive is None:
        return None
    row = conn.execute(
        "SELECT source_event_time, server_receive_time FROM paper_exec_time_provenance WHERE symbol=?",
        (symbol,),
    ).fetchone()
    last = _parse_time(row["source_event_time"]) if row else None
    last_receive = _parse_time(row["server_receive_time"]) if row else None
    identity = stamp_identity(injected=injected, depth=depth)
    return assess_timestamp_provenance(
        event_time=event,
        receive_time=receive,
        last_event_time=last,
        last_receive_time=last_receive,
        future_tolerance_s=FUTURE_TOLERANCE_S,
        regression_tolerance_s=REGRESSION_TOLERANCE_S,
        max_latency_s=MAX_EVENT_RECEIVE_LATENCY_S,
        clock_source_id=identity["clock_source_id"],
        clock_offset_ms=identity["clock_offset_ms"],
        clock_uncertainty_ms=identity["clock_uncertainty_ms"],
    )


def _screen_symbols(conn, symbols, observed_at, now, *, injected: bool, depth: bool):
    items = []
    for symbol in symbols:
        item = _screen_symbol(
            conn, symbol, observed_at, now, injected=injected, depth=depth,
        )
        if item is None:
            return None
        items.append(item)
    causes: list[str] = []
    for item in items:
        for cause in item["causes"]:
            if cause not in causes:
                causes.append(cause)
    summary = dict(items[0])
    summary["trusted"] = not causes
    summary["flag"] = None if not causes else "timestamp_untrusted"
    summary["causes"] = causes
    return summary


def _timestamp_verdict(provenance, account, observed_at, now) -> str | None:
    """Name timestamp_untrusted only when freshness would otherwise accept it,
    or when the receive gap is too large to be a delayed live print.
    """
    if not isinstance(provenance, dict) or provenance.get("trusted") is True:
        return None
    causes = set(provenance.get("causes") or [])
    if causes & {"implausible_latency", "clock_offset_exceeded",
                 "clock_uncertainty_exceeded"}:
        return "timestamp_untrusted"
    if _fresh(account, observed_at, now) and causes & {"future_event", "event_regression"}:
        return "timestamp_untrusted"
    return None


def _bind_provenance(provenance, *, clock_healthy: bool, verdict: str | None):
    return (
        bind_paper_clock_gate(clock_healthy=clock_healthy, timestamp_verdict=verdict),
        _attached_provenance.set(provenance if isinstance(provenance, dict) else None),
    )


def _reset_provenance(tokens) -> None:
    reset_paper_clock_gate(tokens[0])
    _attached_provenance.reset(tokens[1])


def _clock_allows_orders() -> bool:
    from .control_plane.clock import current_clock_health
    health = current_clock_health()
    return health.get("status") == "healthy" and health.get("orders_fail_closed") is False


def _reject_caller_clock(payload: object) -> None:
    from .control_plane.clock import CALLER_CLOCK_FIELDS
    if isinstance(payload, dict) and any(name in payload for name in CALLER_CLOCK_FIELDS):
        raise ValueError("caller_clock_rejected")


def _limits_from_row(row: sqlite3.Row) -> RiskLimits:
    return RiskLimits(
        max_order_notional=_as_float(Decimal(row["max_order_notional"])),
        max_position_notional=_as_float(Decimal(row["max_position_notional"])),
        max_daily_loss=_as_float(Decimal(row["max_daily_loss"])),
        max_gross_exposure=_as_float(Decimal(row["max_gross_exposure"])),
    )


def _validate_limits(limits: RiskLimits) -> None:
    values = (
        limits.max_order_notional, limits.max_position_notional,
        limits.max_daily_loss, limits.max_gross_exposure,
    )
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values):
        raise ValueError("invalid_risk_limits")
    try:
        finite = all(Decimal(str(value)).is_finite() for value in values)
    except InvalidOperation as exc:
        raise ValueError("invalid_risk_limits") from exc
    if (
        not finite
        or limits.max_order_notional <= 0
        or limits.max_position_notional <= 0
        or limits.max_daily_loss < 0
        or limits.max_gross_exposure <= 0
    ):
        raise ValueError("invalid_risk_limits")


def _append_audit(
    conn: sqlite3.Connection, event: str, client_order_id: str | None, payload: dict[str, Any],
) -> tuple[int, str]:
    stored = dict(payload)
    provenance = _attached_provenance.get()
    if isinstance(provenance, dict) and event in _PROVENANCE_EVENTS:
        stored["timestamp_provenance"] = {
            key: provenance[key] for key in _PROVENANCE_FIELDS if key in provenance
        }
    encoded = _canon_json(stored)
    previous = conn.execute(
        "SELECT seq, row_hash FROM paper_exec_audit ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    seq = 1 if previous is None else int(previous["seq"]) + 1
    prev = "GENESIS" if previous is None else previous["row_hash"]
    digest = _row_hash(prev, seq, event, client_order_id, encoded)
    conn.execute(
        """INSERT INTO paper_exec_audit(seq, client_order_id, event, payload, prev_hash, row_hash)
           VALUES (?,?,?,?,?,?)""",
        (seq, client_order_id, event, encoded, prev, digest),
    )
    if isinstance(provenance, dict):
        _remember_event_time(conn, event, stored, provenance)
    stage_journal_event(conn, seq, event, client_order_id, payload)
    return seq, digest


def _commit(conn: sqlite3.Connection) -> None:
    """Commit the journal and its bus rows together, then wake live readers."""
    pending = take_pending(conn)
    conn.commit()
    if pending:
        dispatch_committed(_database(), pending)


def _rollback(conn: sqlite3.Connection) -> None:
    take_pending(conn)
    conn.rollback()


def _verify_audit(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT seq, client_order_id, event, payload, prev_hash, row_hash "
        "FROM paper_exec_audit ORDER BY seq"
    ).fetchall()
    prev = "GENESIS"
    for expected, row in enumerate(rows, start=1):
        if int(row["seq"]) != expected:
            raise ValueError("audit_chain_corrupt")
        digest = _row_hash(prev, expected, row["event"], row["client_order_id"], row["payload"])
        if row["prev_hash"] != prev or row["row_hash"] != digest:
            raise ValueError("audit_chain_corrupt")
        prev = row["row_hash"]


def _apply(
    cash: Decimal, held: Decimal, avg: Decimal, side: str, qty: Decimal, px: Decimal, fee: Decimal,
    *, exact: bool = False,
) -> tuple[Decimal, Decimal, Decimal, Decimal] | None:
    if exact:
        cash_f, held_f, avg_f = Fraction(cash), Fraction(held), Fraction(avg)
        qty_f, price_f, fee_f = Fraction(qty), Fraction(px), Fraction(fee)
        notional = qty_f * price_f
        if side == "BUY":
            total, new_qty = notional + fee_f, held_f + qty_f
            if total > cash_f:
                return None
            return (_finite_decimal(cash_f - total), _finite_decimal(new_qty),
                    _average_cost_decimal((held_f * avg_f + total) / new_qty), Decimal("0"))
        if qty_f > held_f or notional < fee_f:
            return None
        return (_finite_decimal(cash_f + notional - fee_f), _finite_decimal(held_f - qty_f),
                avg, _finite_decimal(qty_f * (price_f - avg_f) - fee_f))
    if side == "BUY":
        total = qty * px + fee
        if total > cash:
            return None
        new_qty = held + qty
        new_avg = (held * avg + qty * px + fee) / new_qty
        return cash - total, new_qty, new_avg, Decimal("0")
    if qty > held:
        return None
    proceeds = qty * px - fee
    if proceeds < 0:
        return None
    delta = qty * (px - avg) - fee
    return cash + proceeds, held - qty, avg, delta


def _closing_settlement_enabled(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT payload FROM paper_exec_audit ORDER BY seq LIMIT 1").fetchone()
    initial = json.loads(row[0]) if row else {}
    if not isinstance(initial, dict):
        raise ValueError("invalid_accounting_initialization")
    model = initial.get("accounting_model")
    if model is not None and model != CLOSING_SETTLEMENT_MODEL:
        raise ValueError("unsupported_accounting_model")
    return model == CLOSING_SETTLEMENT_MODEL


def _finite_decimal(value: Fraction) -> Decimal:
    # Only finite cash flows and already rounded allocations enter this helper.
    # Do not round a closing residual using the ambient Decimal context.
    with localcontext(Context(prec=4096)) as context:
        context.traps[Inexact] = True
        return _ledger_decimal(Decimal(value.numerator) / Decimal(value.denominator))


def _average_cost_decimal(value: Fraction) -> Decimal:
    # Keep finite costs exactly. Only a repeating average needs the historical
    # 28-digit display allocation, under an explicit, reproducible context.
    denominator = value.denominator
    for factor in (2, 5):
        while denominator % factor == 0:
            denominator //= factor
    if denominator == 1:
        return _finite_decimal(value)
    with localcontext(Context(prec=28)):
        return _ledger_decimal(Decimal(value.numerator) / Decimal(value.denominator))


def _fill_cashflow(side: str, qty: Decimal, px: Decimal, fee: Decimal) -> Fraction:
    notional = Fraction(qty) * Fraction(px)
    return (notional if side == "SELL" else -notional) - Fraction(fee)


def _closing_delta(conn, symbol, qty, px, fee):
    flow, allocated = Fraction(0), Fraction(0)
    for fill in conn.execute("SELECT * FROM paper_exec_fills WHERE symbol=? ORDER BY seq", (symbol,)):
        flow += _fill_cashflow(fill["side"], Decimal(fill["quantity"]), Decimal(fill["price"]), Decimal(fill["fee"]))
        allocated += Fraction(Decimal(fill["realized_pnl"]))
    return _finite_decimal(flow + _fill_cashflow("SELL", qty, px, fee) - allocated)


def _recompute(conn: sqlite3.Connection) -> tuple[Decimal, Decimal, dict[str, tuple[Decimal, Decimal]]]:
    account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
    if account is None:
        raise ValueError("account_not_initialized")
    cash = Decimal(account["initial_cash"])
    realized = Decimal("0")
    settle = _closing_settlement_enabled(conn)
    flows: dict[str, Fraction] = {}
    allocated: dict[str, Fraction] = {}
    positions: dict[str, tuple[Decimal, Decimal]] = {}
    fills = conn.execute("SELECT * FROM paper_exec_fills ORDER BY seq").fetchall()
    adjustments = _stored_corporate_actions(conn)
    adjustment_at = 0
    for fill in fills:
        while adjustment_at < len(adjustments) and adjustments[adjustment_at][0] < int(fill["seq"]):
            cash, realized, positions = _replay_corporate_action(
                cash, realized, positions, adjustments[adjustment_at][1], exact=settle,
            )
            adjustment_at += 1
        held, avg = positions.get(fill["symbol"], (Decimal("0"), Decimal("0")))
        applied = _apply(
            cash, held, avg, fill["side"], Decimal(fill["quantity"]),
            Decimal(fill["price"]), Decimal(fill["fee"]), exact=settle,
        )
        if applied is None:
            raise ValueError("reconciliation_break")
        cash, new_qty, new_avg, delta = applied
        if settle:
            symbol = fill["symbol"]
            flows[symbol] = flows.get(symbol, Fraction(0)) + _fill_cashflow(
                fill["side"], Decimal(fill["quantity"]), Decimal(fill["price"]), Decimal(fill["fee"]),
            )
            if new_qty == 0:
                delta = _finite_decimal(flows[symbol] - allocated.get(symbol, Fraction(0)))
            allocated[symbol] = allocated.get(symbol, Fraction(0)) + Fraction(delta)
            realized = _finite_decimal(Fraction(realized) + Fraction(delta))
        else:
            realized += delta
        if new_qty == 0:
            positions.pop(fill["symbol"], None)
        else:
            positions[fill["symbol"]] = (new_qty, new_avg)
        if Decimal(fill["realized_pnl"]) != delta:
            raise ValueError("reconciliation_break")
    while adjustment_at < len(adjustments):
        cash, realized, positions = _replay_corporate_action(
            cash, realized, positions, adjustments[adjustment_at][1], exact=settle,
        )
        adjustment_at += 1
    return cash, realized, positions


def _stored_corporate_actions(conn: sqlite3.Connection) -> list[tuple[int, dict[str, Any]]]:
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_exec_corporate_applications'"
    ).fetchone()
    if present is None:
        return []
    rows = []
    for row in conn.execute(
        "SELECT audit_seq, payload FROM paper_exec_corporate_applications ORDER BY audit_seq"
    ):
        rows.append((int(row["audit_seq"]), json.loads(row["payload"])))
    return rows


def corporate_action_view(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_exec_corporate_applications'"
    ).fetchone()
    if present is None:
        return []
    return [
        {
            "content_hash": row["content_hash"], "symbol": row["symbol"],
            "action_type": row["action_type"], "effective_at": row["effective_at"],
        }
        for row in conn.execute(
            """SELECT content_hash, symbol, action_type, effective_at
               FROM paper_exec_corporate_applications ORDER BY audit_seq"""
        )
    ]


def _replay_corporate_action(cash, realized, positions, payload, *, exact: bool):
    """Replay one journaled master action. A mismatch with the stored position fails."""
    symbol = payload["symbol"]
    qty, avg = positions.get(symbol, (Decimal("0"), Decimal("0")))
    if _canonical(qty) != payload["quantity_before"] or _canonical(avg) != payload["average_cost_before"]:
        raise ValueError("reconciliation_break")
    if payload["action_type"] == "split":
        ratio = Decimal(payload["ratio"])
        new_qty = _finite_decimal(Fraction(qty) * Fraction(ratio))
        new_avg = _finite_decimal(Fraction(avg) / Fraction(ratio)) if qty != 0 else Decimal("0")
        if (
            Fraction(qty) * Fraction(avg) != Fraction(new_qty) * Fraction(new_avg)
            or payload.get("cash_delta") != "0"
        ):
            raise ValueError("reconciliation_break")
    elif payload["action_type"] == "symbol_change":
        target = payload.get("new_symbol")
        if (
            not isinstance(target, str) or target == symbol or payload.get("cash_delta") != "0"
            or payload["quantity_after"] != payload["quantity_before"]
            or payload["average_cost_after"] != payload["average_cost_before"]
            or (qty != 0 and target in positions)
        ):
            raise ValueError("reconciliation_break")
        positions.pop(symbol, None)
        if qty != 0:
            positions[target] = (qty, avg)
        return cash, realized, positions
    elif payload["action_type"] == "cash_dividend":
        credit = _finite_decimal(Fraction(qty) * Fraction(Decimal(payload["cash_per_share"])))
        new_qty, new_avg = qty, avg
        cash = _finite_decimal(Fraction(cash) + Fraction(credit)) if exact else cash + credit
        realized = _finite_decimal(Fraction(realized) + Fraction(credit)) if exact else realized + credit
        if _canonical(credit) != payload["cash_delta"]:
            raise ValueError("reconciliation_break")
    else:
        raise ValueError("reconciliation_break")
    if _canonical(new_qty) != payload["quantity_after"] or _canonical(new_avg) != payload["average_cost_after"]:
        raise ValueError("reconciliation_break")
    if new_qty == 0:
        positions.pop(symbol, None)
    else:
        positions[symbol] = (new_qty, new_avg)
    return cash, realized, positions


def _marks(conn: sqlite3.Connection) -> dict[str, Decimal]:
    return {
        row["symbol"]: Decimal(row["price"])
        for row in conn.execute("SELECT symbol, price FROM paper_exec_marks")
    }


def _expected_unrealized(
    positions: dict[str, tuple[Decimal, Decimal]], marks: dict[str, Decimal],
    *, exact: bool = False,
) -> tuple[Decimal, list[str]]:
    """Mark long paper inventory. An unmarked name contributes zero and is listed."""
    total = Decimal("0")
    unmarked: list[str] = []
    for symbol, (qty, avg) in sorted(positions.items()):
        if symbol not in marks:
            unmarked.append(symbol)
            continue
        if exact:
            total = _finite_decimal(Fraction(total) + Fraction(qty) * (Fraction(marks[symbol]) - Fraction(avg)))
        else:
            total += qty * (marks[symbol] - avg)
    return total, unmarked


def _open_positions(conn: sqlite3.Connection) -> dict[str, tuple[Decimal, Decimal]]:
    return {
        row["symbol"]: (Decimal(row["quantity"]), Decimal(row["average_cost"]))
        for row in conn.execute(
            "SELECT symbol, quantity, average_cost FROM paper_exec_positions"
        )
    }


def _fresh_mark_prices(
    conn: sqlite3.Connection, account: sqlite3.Row, now: object,
) -> dict[str, Decimal]:
    prices: dict[str, Decimal] = {}
    for row in conn.execute("SELECT symbol, price, observed_at FROM paper_exec_marks"):
        if _fresh(account, row["observed_at"], now):
            prices[row["symbol"]] = Decimal(row["price"])
    return prices


def _buy_exposure_price(
    conn: sqlite3.Connection, account: sqlite3.Row, symbol: str, price: Decimal, now: object,
) -> Decimal:
    """Price used to project long exposure for a buy.

    The order price stays the cash price. A fresh stored mark above it is the
    exposure price, so a lower order cannot hide a mark-up. A missing or stale
    mark is not used.
    """
    marked = _fresh_mark_prices(conn, account, now).get(symbol)
    if marked is None or marked <= price:
        return price
    return marked


def _raise_buy_exposure(
    conn: sqlite3.Connection, account: sqlite3.Row, symbol: str, price: Decimal,
    position: Decimal, gross: Decimal, added_qty: Decimal, now: object,
) -> tuple[Decimal, Decimal]:
    """Lift buy notionals that were marked at ``price`` up to a fresh mark.

    ``position`` and ``gross`` already value ``symbol`` at ``price``. The risk
    check adds ``added_qty * price`` afterwards. The uplift makes that sum
    equal a projection of held and added quantity at the higher mark. Resting
    buys stay reserved at their own limits.
    """
    exposure = _buy_exposure_price(conn, account, symbol, price, now)
    if exposure == price:
        return position, gross
    held, _average = _position(conn, symbol)
    uplift = (Fraction(held) + Fraction(added_qty)) * (Fraction(exposure) - Fraction(price))
    return _finite_decimal(Fraction(position) + uplift), _finite_decimal(Fraction(gross) + uplift)


def _adverse_daily_pnl(
    conn: sqlite3.Connection, account: sqlite3.Row, *, symbol: str, price: Decimal, now: object,
) -> tuple[Decimal | None, str | None]:
    """Realized P&L plus adverse unrealized loss, and the gate reason if any.

    Unrealized gains do not reduce a realized loss. The execution price is a
    fresh observation for ``symbol``; a fresher stored mark is used when it is
    lower. Any other holding without a fresh mark makes the loss unknown.
    A known realized breach is reported even when marks are missing.
    """
    limit = Decimal(account["max_daily_loss"])
    realized = Decimal(account["realized_pnl"])
    positions = _open_positions(conn)
    if not positions:
        reason = "daily_loss_limit_reached" if realized <= -limit else None
        return realized, reason
    fresh = _fresh_mark_prices(conn, account, now)
    marks: dict[str, Decimal] = {}
    for held in positions:
        if held == symbol:
            observed = price
            if held in fresh:
                observed = min(observed, fresh[held])
            marks[held] = observed
        elif held in fresh:
            marks[held] = fresh[held]
    unrealized, unmarked = _expected_unrealized(positions, marks, exact=_closing_settlement_enabled(conn))
    if unmarked:
        if realized <= -limit:
            return realized, "daily_loss_limit_reached"
        return None, "unrealized_pnl_unavailable"
    adverse = _finite_decimal(Fraction(realized) + min(Fraction(unrealized), Fraction(0)))
    if adverse <= -limit:
        return adverse, "daily_loss_limit_reached"
    return adverse, None


def _order_breaks(conn: sqlite3.Connection) -> list[str]:
    exact = _closing_settlement_enabled(conn)
    breaks: list[str] = []
    filled_by_order: dict[str, Decimal] = {}
    fee_by_order: dict[str, Decimal] = {}
    seen_orders: set[str] = set()
    for fill in conn.execute("SELECT * FROM paper_exec_fills ORDER BY seq"):
        qty = Decimal(fill["quantity"])
        price = Decimal(fill["price"])
        fee = Decimal(fill["fee"])
        if qty <= 0 or price <= 0 or fee < 0:
            breaks.append(f"fill_economics:{fill['client_fill_id']}")
        seen_orders.add(fill["client_order_id"])
        prior_qty = filled_by_order.get(fill["client_order_id"], Decimal("0"))
        prior_fee = fee_by_order.get(fill["client_order_id"], Decimal("0"))
        filled_by_order[fill["client_order_id"]] = (
            _finite_decimal(Fraction(prior_qty) + Fraction(qty)) if exact else prior_qty + qty)
        fee_by_order[fill["client_order_id"]] = (
            _finite_decimal(Fraction(prior_fee) + Fraction(fee)) if exact else prior_fee + fee)
    known: set[str] = set()
    for order in conn.execute("SELECT * FROM paper_exec_orders"):
        key = order["client_order_id"]
        known.add(key)
        state = order["state"]
        qty = Decimal(order["quantity"])
        filled = Decimal(order["filled_quantity"])
        leaves = Decimal(order["leaves_quantity"])
        actual = filled_by_order.get(key, Decimal("0"))
        if state not in ORDER_STATES or state == "new":
            breaks.append(f"order_state:{key}")
        if _column(order, "time_in_force", "day") != "day":
            breaks.append(f"time_in_force:{key}")
        if actual != filled:
            breaks.append(f"filled_quantity:{key}")
        if fee_by_order.get(key, Decimal("0")) > Decimal(order["fee"]):
            breaks.append(f"fill_fee:{key}")
        if state == "rejected" and (filled != 0 or leaves != 0):
            breaks.append(f"rejected_residue:{key}")
        elif state == "accepted" and (filled != 0 or leaves != qty):
            breaks.append(f"accepted_residue:{key}")
        elif state == "partially_filled" and (
            filled <= 0 or leaves <= 0 or (
                Fraction(filled) + Fraction(leaves) != Fraction(qty) if exact else filled + leaves != qty)
        ):
            breaks.append(f"partial_residue:{key}")
        elif state == "filled" and (leaves != 0 or filled != qty):
            breaks.append(f"filled_residue:{key}")
        elif state == "cancelled" and (leaves != 0 or filled > qty):
            breaks.append(f"cancelled_residue:{key}")
        elif state == "expired" and (leaves != 0 or filled >= qty):
            breaks.append(f"expired_residue:{key}")
        if order["execution_mode"] not in ("immediate", "working"):
            breaks.append(f"execution_mode:{key}")
        for fill in conn.execute(
            "SELECT * FROM paper_exec_fills WHERE client_order_id=?", (key,)
        ):
            if fill["symbol"] != order["symbol"] or fill["side"] != order["side"]:
                breaks.append(f"fill_order_mismatch:{fill['client_fill_id']}")
            worse = (
                order["side"] == "BUY" and Decimal(fill["price"]) > Decimal(order["price"])
            ) or (
                order["side"] == "SELL" and Decimal(fill["price"]) < Decimal(order["price"])
            )
            if worse:
                breaks.append(f"fill_price:{fill['client_fill_id']}")
    for key in seen_orders - known:
        breaks.append(f"orphan_fill:{key}")
    return breaks


# Stored values that cannot even be parsed/compared (non-numeric cash,
# NaN/Infinity marks, ...) are a corrupt book.  Every caller of
# _reconcile_breaks -- the order integrity gate and the collateral /
# counterparty / asset-exposure / stress / surveillance / attribution /
# strategy-P&L reports -- treats a non-empty break list as fail-closed,
# but none of them catches InvalidOperation/OverflowError, so a corrupt
# stored value used to escape as a 500 (and, on the submit path, as an
# unhandled exception instead of a rejection).  Convert it to a break
# here, at the one choke point, mirroring paper_capital's handling.
_CORRUPT_BOOK_ERRORS = (
    ValueError, ArithmeticError, TypeError, KeyError, AttributeError,
    IndexError,
)


def _reconcile_breaks(conn: sqlite3.Connection) -> list[str]:
    try:
        return _reconcile_breaks_inner(conn)
    except _CORRUPT_BOOK_ERRORS:
        return ["corrupt_book"]


def _reconcile_breaks_inner(conn: sqlite3.Connection) -> list[str]:
    account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
    if account is None:
        return []
    try:
        cash, realized, positions = _recompute(conn)
    except ValueError:
        return ["recompute_failed"]
    breaks = []
    if Decimal(account["cash"]) != cash:
        breaks.append("cash")
    if Decimal(account["realized_pnl"]) != realized:
        breaks.append("realized_pnl")
    stored = {
        row["symbol"]: (Decimal(row["quantity"]), Decimal(row["average_cost"]))
        for row in conn.execute("SELECT * FROM paper_exec_positions")
    }
    if set(stored) != set(positions):
        breaks.append("position_symbols")
    for symbol, (qty, avg) in positions.items():
        if stored.get(symbol) != (qty, avg):
            breaks.append(f"position:{symbol}")
    expected_unrealized, _unmarked = _expected_unrealized(
        positions, _marks(conn), exact=_closing_settlement_enabled(conn))
    recorded_unrealized = Decimal(account["unrealized_pnl"]) if "unrealized_pnl" in account.keys() else Decimal("0")
    if recorded_unrealized != expected_unrealized:
        breaks.append("unrealized_pnl")
    breaks.extend(_order_breaks(conn))
    breaks.extend(_journal_projection_breaks(conn))
    from .paper_depth_execution import projection_breaks
    breaks.extend(projection_breaks(conn))
    breaks.extend(_broker_gate_breaks(conn))
    from .paper_broker_reservations import projection_breaks as reservation_breaks
    breaks.extend(reservation_breaks(conn))
    from .paper_broker_execution_store import projection_breaks as execution_evidence_breaks
    breaks.extend(execution_evidence_breaks(conn))
    return breaks


def _journal_schema(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT payload FROM paper_exec_audit WHERE seq=1").fetchone()
    payload = json.loads(row[0]) if row else {}
    return JOURNAL_SCHEMA if isinstance(payload, dict) and payload.get("journal_schema") == JOURNAL_SCHEMA else "legacy_unbound"


def _journal_projection_breaks(conn: sqlite3.Connection) -> list[str]:
    """Bind mutable account projections to the already verified event chain.

    Older journals lack complete fill/mark economics. Preserve their existing
    arithmetic reconciliation without claiming the new journal-bound contract.
    A privileged rewrite of the chain itself still requires an external anchor
    to detect; this function does not replace independent evidence custody.
    """
    if _journal_schema(conn) != JOURNAL_SCHEMA:
        return []
    exact = _closing_settlement_enabled(conn)
    try:
        rows = conn.execute("SELECT * FROM paper_exec_audit ORDER BY seq").fetchall()
        initial = json.loads(rows[0]["payload"])
        if rows[0]["event"] != "account_initialized":
            return ["journal_initialization"]
        account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
        breaks = []
        if initial["cash"] != account["initial_cash"]:
            breaks.append("journal_initial_cash")
        if initial["risk_policy"] != {field: account[field] for field in _JOURNAL_POLICY_FIELDS}:
            breaks.append("journal_risk_policy")
        orders, fills, marks = {}, {}, {}
        filled_order_ids = set()
        kill_switch = False
        for row in rows[1:]:
            event, key, payload = row["event"], row["client_order_id"], json.loads(row["payload"])
            if not isinstance(payload, dict):
                raise ValueError("invalid_journal_payload")
            if event == "order_decided":
                if key in orders or not isinstance(key, str):
                    raise TypeError("duplicate_or_invalid_journal_order")
                state = payload["state"]
                if state not in {"accepted", "filled", "rejected"}:
                    raise ValueError("invalid_initial_order_state")
                orders[key] = {
                    field: payload[field] for field in (
                        "symbol", "side", "quantity", "price", "fee", "status", "state",
                        "reason", "execution_mode", "created_at",
                    )
                }
                for field in ("time_in_force", "expires_at", "venue"):
                    if field in payload:
                        orders[key][field] = payload[field]
                orders[key].update({
                    "risk_decision_id": row["row_hash"],
                    "limits_evaluated": int(payload["limits_evaluated"] is True),
                    "filled_quantity": payload["quantity"] if state == "filled" else "0",
                    "leaves_quantity": payload["quantity"] if state == "accepted" else "0",
                })
            elif event == "fill_recorded":
                order = orders[key]
                seq = payload["fill_seq"]
                if type(seq) is not int or seq <= 0 or seq in fills:
                    raise ValueError("duplicate_journal_fill")
                if payload["risk_decision_id"] != order["risk_decision_id"]:
                    raise ValueError("journal_fill_risk_mismatch")
                if payload["symbol"] != order["symbol"] or payload["side"] != order["side"]:
                    raise ValueError("journal_fill_order_mismatch")
                qty = _number(payload["quantity"], positive=True)
                if order["execution_mode"] == "immediate":
                    if key in filled_order_ids or order["state"] != "filled" or (
                        qty != Decimal(order["quantity"]) or payload["fee"] != order["fee"]
                    ):
                        raise ValueError("invalid_immediate_fill")
                    target = "filled"
                else:
                    leaves = (_finite_decimal(Fraction(order["leaves_quantity"]) - Fraction(qty))
                              if exact else Decimal(order["leaves_quantity"]) - qty)
                    if leaves < 0:
                        raise ValueError("journal_overfill")
                    target = "filled" if leaves == 0 else "partially_filled"
                    order_transition(order["state"], target)
                    filled = (_finite_decimal(Fraction(order["filled_quantity"]) + Fraction(qty))
                              if exact else Decimal(order["filled_quantity"]) + qty)
                    order["filled_quantity"] = _canonical(filled)
                    order["leaves_quantity"] = _canonical(leaves)
                if payload["state"] != target:
                    raise ValueError("journal_fill_state_mismatch")
                order.update({"state": target, "status": target})
                filled_order_ids.add(key)
                fills[seq] = {
                    "seq": seq, "client_order_id": key,
                    **{field: payload[field] for field in (
                        "client_fill_id", "symbol", "side", "quantity", "price", "fee", "realized_pnl",
                    )},
                }
            elif event == "order_cancelled":
                order = orders[key]
                if payload["filled_quantity"] != order["filled_quantity"] or (
                    payload["released_quantity"] != order["leaves_quantity"]
                ):
                    raise ValueError("journal_cancel_quantity_mismatch")
                order_transition(order["state"], "cancelled")
                order.update({"state": "cancelled", "status": "cancelled", "leaves_quantity": "0"})
            elif event == "order_expired":
                order = orders[key]
                if payload["filled_quantity"] != order["filled_quantity"] or (
                    payload["released_quantity"] != order["leaves_quantity"]
                ):
                    raise ValueError("journal_expire_quantity_mismatch")
                order_transition(order["state"], "expired")
                order.update({"state": "expired", "status": "expired", "leaves_quantity": "0"})
            elif event == "mark_to_market":
                for symbol, price in payload["marks"].items():
                    marks[symbol] = {"symbol": symbol, "price": price, "observed_at": payload["observed_at"]}
            elif event == "kill_switch_set":
                if type(payload["active"]) is not bool:
                    raise ValueError("invalid_journal_kill_switch")
                kill_switch = payload["active"]
            elif event == "account_initialized":
                raise ValueError("duplicate_journal_initialization")
        recorded_orders = {row["client_order_id"]: dict(row)
                           for row in conn.execute("SELECT * FROM paper_exec_orders")}
        if set(orders) != set(recorded_orders):
            breaks.append("journal_order_inventory")
        for key, expected in orders.items():
            actual = recorded_orders.get(key, {})
            if any(actual.get(field) != value for field, value in expected.items()):
                breaks.append(f"journal_order:{key}")
        recorded_fills = {row["seq"]: dict(row) for row in conn.execute("SELECT * FROM paper_exec_fills")}
        if fills != recorded_fills:
            breaks.append("journal_fills")
        recorded_marks = {row["symbol"]: dict(row) for row in conn.execute("SELECT * FROM paper_exec_marks")}
        if marks != recorded_marks:
            breaks.append("journal_marks")
        if account["kill_switch"] != int(kill_switch):
            breaks.append("journal_kill_switch")
        return breaks
    except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
        return ["journal_projection_invalid"]


def _assert_ready(conn: sqlite3.Connection, *, allow_broker_break: bool = False) -> None:
    """Verify book integrity; order release may proceed under the broker halt.

    A broker mismatch blocks new orders and fills, but cannot prevent cancelling
    or expiring existing reservations. Every internal reconciliation and journal
    check remains mandatory for those risk-reducing transitions.
    """
    account = conn.execute("SELECT 1 FROM paper_exec_meta WHERE id=1").fetchone()
    if account is None:
        raise ValueError("account_not_initialized")
    _verify_audit(conn)
    breaks = _reconcile_breaks(conn)
    if allow_broker_break:
        breaks = [item for item in breaks if item != "broker_reconciliation"]
    if breaks:
        raise ValueError("reconciliation_break")


def _book(conn: sqlite3.Connection, symbol: str, price: Decimal) -> tuple[Decimal, Decimal]:
    symbol_notional = Decimal("0")
    gross = Decimal("0")
    marks = _marks(conn)
    for row in conn.execute("SELECT * FROM paper_exec_positions"):
        qty = Decimal(row["quantity"])
        mark = price if row["symbol"] == symbol else marks.get(
            row["symbol"], Decimal(row["average_cost"])
        )
        gross = _finite_decimal(Fraction(gross) + abs(Fraction(qty) * Fraction(mark)))
        if row["symbol"] == symbol:
            symbol_notional = _finite_decimal(Fraction(qty) * Fraction(price))
    return symbol_notional, gross


def _public(order: sqlite3.Row, fill: sqlite3.Row | None, *, replay: bool) -> dict[str, Any]:
    body = {
        "client_order_id": order["client_order_id"],
        "status": "idempotent_replay" if replay else order["status"],
        "original_status": order["status"],
        "state": order["state"],
        "filled_quantity": order["filled_quantity"],
        "leaves_quantity": order["leaves_quantity"],
        "execution_mode": order["execution_mode"],
        "time_in_force": _column(order, "time_in_force", "day"),
        "expires_at": _column(order, "expires_at", ""),
        "venue": _column(order, "venue", ""),
        "reason": order["reason"],
        "limits_evaluated": bool(order["limits_evaluated"]),
        "risk_decision_id": order["risk_decision_id"],
        "fill": None if fill is None else {
            "seq": int(fill["seq"]),
            "client_fill_id": fill["client_fill_id"],
            "quantity": fill["quantity"],
            "price": fill["price"],
            "realized_pnl": fill["realized_pnl"],
        },
        "live_execution": False,
        "broker_order_submitted": False,
        "mode": "paper_only",
    }
    return body


def _position(conn: sqlite3.Connection, symbol: str) -> tuple[Decimal, Decimal]:
    row = conn.execute(
        "SELECT quantity, average_cost FROM paper_exec_positions WHERE symbol=?", (symbol,)
    ).fetchone()
    if row is None:
        return Decimal("0"), Decimal("0")
    return Decimal(row["quantity"]), Decimal(row["average_cost"])


def _charged_fee(conn: sqlite3.Connection, client_order_id: str) -> Decimal:
    exact = _closing_settlement_enabled(conn)
    total = Decimal("0")
    for row in conn.execute(
        "SELECT fee FROM paper_exec_fills WHERE client_order_id=?", (client_order_id,)
    ):
        total = (_finite_decimal(Fraction(total) + Fraction(row["fee"]))
                 if exact else total + Decimal(row["fee"]))
    return total


def _reserved(conn: sqlite3.Connection) -> tuple[Decimal, dict[str, Decimal]]:
    """Cash and shares already committed to open paper orders."""
    cash = Decimal("0")
    sells: dict[str, Decimal] = {}
    rows = conn.execute(
        """SELECT * FROM paper_exec_orders
           WHERE state IN ('accepted', 'partially_filled')"""
    )
    for row in rows:
        leaves = Decimal(row["leaves_quantity"])
        remaining_fee = _finite_decimal(Fraction(row["fee"]) - Fraction(_charged_fee(conn, row["client_order_id"])))
        if remaining_fee < 0:
            remaining_fee = Decimal("0")
        if row["side"] == "BUY":
            cash = _finite_decimal(Fraction(cash) + Fraction(leaves) * Fraction(row["price"]) + Fraction(remaining_fee))
        else:
            sells[row["symbol"]] = _finite_decimal(Fraction(sells.get(row["symbol"], Decimal("0"))) + Fraction(leaves))
    from .paper_broker_reservations import reserved
    broker_cash, broker_sells = reserved(conn)
    cash = _finite_decimal(Fraction(cash) + Fraction(broker_cash))
    for symbol, quantity in broker_sells.items():
        sells[symbol] = _finite_decimal(Fraction(sells.get(symbol, Decimal(0))) + Fraction(quantity))
    return cash, sells


def _open_buy_exposure(conn: sqlite3.Connection, symbol: str, now=None) -> tuple[Decimal, Decimal]:
    symbol_notional = Decimal("0")
    gross = Decimal("0")
    rows = conn.execute(
        """SELECT symbol, leaves_quantity, price FROM paper_exec_orders
           WHERE state IN ('accepted', 'partially_filled') AND side='BUY'"""
    )
    for row in rows:
        notion = Fraction(row["leaves_quantity"]) * Fraction(row["price"])
        gross = _finite_decimal(Fraction(gross) + notion)
        if row["symbol"] == symbol:
            symbol_notional = _finite_decimal(Fraction(symbol_notional) + notion)
    from .paper_broker_reservations import exposure_orders
    account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
    marks = _fresh_mark_prices(conn, account, now)
    for row in exposure_orders(conn):
        if row["side"] != "BUY":
            continue
        price = max(Decimal(row["price"]), marks.get(row["symbol"], Decimal(0)))
        notion = Fraction(row["leaves_quantity"]) * Fraction(price)
        gross = _finite_decimal(Fraction(gross) + notion)
        if row["symbol"] == symbol:
            symbol_notional = _finite_decimal(Fraction(symbol_notional) + notion)
    return symbol_notional, gross


def execution_context(
    *, symbol: Any, price: Any, side: str = "BUY", now: object = None,
) -> dict[str, Any]:
    """Read authoritative paper risk inputs from one consistent ledger snapshot.

    This is proposal context, not an approval: submission and working fills
    independently recheck the persisted account inside their write transaction.
    ``now`` is the decision clock used to decide whether stored marks are fresh.
    """
    normalized = _normalize_symbol(symbol)
    px = _number(price, positive=True)
    if not isinstance(side, str) or side.upper() not in ("BUY", "SELL"):
        raise ValueError("invalid_side")
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN")
            _assert_ready(conn)
            account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
            if _stored_freshness_bounds(account) is None:
                # Consumers float() these budgets; never hand out a stored
                # policy that would widen freshness past the ceilings.
                raise ValueError("invalid_freshness_bounds")
            position, gross = _book(conn, normalized, px)
            if side.upper() == "BUY":
                pending_position, pending_gross = _open_buy_exposure(conn, normalized, now)
                position = _finite_decimal(Fraction(position) + Fraction(pending_position))
                gross = _finite_decimal(Fraction(gross) + Fraction(pending_gross))
                position, gross = _raise_buy_exposure(
                    conn, account, normalized, px, position, gross, Decimal("0"), now,
                )
            limits = _limits_from_row(account)
            adverse, _loss_reason = _adverse_daily_pnl(
                conn, account, symbol=normalized, price=px, now=now,
            )
            from .paper_broker_reservations import accounting_pending
            pending = accounting_pending(conn)
            if pending:
                adverse = None
            return {
                "current_position_notional": _canonical(position),
                "current_gross_exposure": _canonical(gross),
                "buy_exposure_price": _canonical(
                    _buy_exposure_price(conn, account, normalized, px, now)
                ),
                "daily_pnl": account["realized_pnl"] if adverse is None else _canonical(adverse),
                "adverse_daily_pnl": None if adverse is None else _canonical(adverse),
                "daily_loss_ready": adverse is not None,
                "daily_loss_basis": DAILY_LOSS_BASIS,
                **({"new_risk_allowed": False, "reason": "broker_fills_require_accounting",
                    "broker_accounting_pending": True} if pending else {}),
                "cash": account["cash"],
                "kill_switch_active": bool(account["kill_switch"])
                or paper_kill_switch_explicitly_engaged(),
                "limits": {
                    name: getattr(limits, name) for name in (
                        "max_order_notional", "max_position_notional", "max_daily_loss",
                        "max_gross_exposure",
                    )
                },
                "max_market_age_seconds": account["max_market_age_seconds"],
                "max_future_skew_seconds": account["max_future_skew_seconds"],
                "live_execution": False,
                "broker_order_submitted": False,
                "mode": "paper_only",
            }
        finally:
            _rollback(conn)
            conn.close()


def _fill_risk_reason(
    conn: sqlite3.Connection, account: sqlite3.Row, order: sqlite3.Row,
    quantity: Decimal, price: Decimal, now: object, *, market_data_fresh: bool,
    fee: Decimal = Decimal("0"), observed_at: object = None,
) -> str | None:
    """An accepted order is not a permanent exemption from current risk limits."""
    position, gross = _book(conn, order["symbol"], price)
    if order["side"] == "BUY":
        pending_position, pending_gross = _open_buy_exposure(conn, order["symbol"], now)
        # Replace this fill's reservation with its actual execution notional.
        released = Fraction(quantity) * Fraction(order["price"])
        position = _finite_decimal(Fraction(position) + Fraction(pending_position) - released)
        gross = _finite_decimal(Fraction(gross) + Fraction(pending_gross) - released)
        position, gross = _raise_buy_exposure(
            conn, account, order["symbol"], price, position, gross, quantity, now,
        )
    approved, reason, _evaluated, _inputs = _decide_pretrade(
        conn, account, side=order["side"], symbol=order["symbol"],
        qty=quantity, price=price, position=position, gross=gross, now=now,
        kill_switch_active=effective_paper_kill_switch(
            persisted=bool(account["kill_switch"])),
        market_data_fresh=market_data_fresh, risk_service_available=True,
        as_of=now if isinstance(now, str) else None,
        fee=fee, observed_at=observed_at,
    )
    return None if approved else reason


def _decimal_risk_reason(
    conn: sqlite3.Connection, account: sqlite3.Row, side: str, symbol: str,
    qty: Decimal, price: Decimal, position: Decimal, gross: Decimal, now: object,
) -> str | None:
    """Veto float approvals against exact ledger amounts at risk boundaries.

    Repeating average costs and realized P&L cannot round-trip through float.
    They must remain usable risk inputs without letting float rounding approve
    an amount just beyond a persisted limit. Adverse unrealized loss is part
    of that exact check. Buy notionals passed here already use a higher fresh
    mark when one exists. A missing mark on another holding fails closed.
    """
    notional = Fraction(qty) * Fraction(price)
    if notional > Fraction(account["max_order_notional"]):
        return "max_order_notional_exceeded"
    if side == "BUY":
        if Fraction(position) + notional > Fraction(account["max_position_notional"]):
            return "max_position_notional_exceeded"
        _adverse, loss_reason = _adverse_daily_pnl(
            conn, account, symbol=symbol, price=price, now=now,
        )
        if loss_reason is not None:
            return loss_reason
        if Fraction(gross) + notional > Fraction(account["max_gross_exposure"]):
            return "exposure_budget_exceeded"
    elif notional > position or notional > gross:
        return "invalid_order_or_position"
    return None


def _refresh_unrealized(conn: sqlite3.Connection) -> None:
    positions = {
        row["symbol"]: (Decimal(row["quantity"]), Decimal(row["average_cost"]))
        for row in conn.execute("SELECT symbol, quantity, average_cost FROM paper_exec_positions")
    }
    expected, _unmarked = _expected_unrealized(positions, _marks(conn), exact=_closing_settlement_enabled(conn))
    conn.execute(
        "UPDATE paper_exec_meta SET unrealized_pnl=? WHERE id=1", (_canonical(expected),)
    )


def _persist_application(
    conn: sqlite3.Connection, account: sqlite3.Row, symbol: str, side: str,
    qty: Decimal, px: Decimal, fee: Decimal,
) -> Decimal | None:
    held, avg = _position(conn, symbol)
    settle = _closing_settlement_enabled(conn)
    applied = _apply(Decimal(account["cash"]), held, avg, side, qty, px, fee, exact=settle)
    if applied is None:
        return None
    new_cash, new_qty, new_avg, realized_delta = applied
    if settle:
        if new_qty == 0:
            realized_delta = _closing_delta(conn, symbol, qty, px, fee)
        new_realized = _finite_decimal(Fraction(Decimal(account["realized_pnl"])) + Fraction(realized_delta))
    else:
        new_realized = Decimal(account["realized_pnl"]) + realized_delta
    conn.execute(
        "UPDATE paper_exec_meta SET cash=?, realized_pnl=? WHERE id=1",
        (_canonical(new_cash), _canonical(new_realized)),
    )
    if new_qty == 0:
        conn.execute("DELETE FROM paper_exec_positions WHERE symbol=?", (symbol,))
    else:
        conn.execute(
            """INSERT INTO paper_exec_positions(symbol, quantity, average_cost)
               VALUES (?,?,?) ON CONFLICT(symbol) DO UPDATE SET
               quantity=excluded.quantity, average_cost=excluded.average_cost""",
            (symbol, _canonical(new_qty), _canonical(new_avg)),
        )
    _refresh_unrealized(conn)
    return realized_delta


def _latest_fill(conn: sqlite3.Connection, client_order_id: str) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM paper_exec_fills WHERE client_order_id=?
           ORDER BY seq DESC LIMIT 1""",
        (client_order_id,),
    ).fetchone()


def initialize_paper_account(
    initial_cash: Any,
    limits: RiskLimits | None = None,
    max_market_age_seconds: Any = "300",
    max_future_skew_seconds: Any = "60",
) -> dict[str, Any]:
    _refuse_live(False)
    limits = limits or RiskLimits()
    _validate_limits(limits)
    cash = _number(initial_cash, positive=True)
    max_age = _number(max_market_age_seconds, positive=True)
    skew = _number(max_future_skew_seconds)
    if max_age > MAX_MARKET_AGE_SECONDS or skew > MAX_FUTURE_SKEW_SECONDS:
        raise ValueError("invalid_freshness_bounds")
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            hold_paper_authority(conn)
            if conn.execute("SELECT 1 FROM paper_exec_meta WHERE id=1").fetchone():
                raise ValueError("account_already_initialized")
            conn.execute(
                """INSERT INTO paper_exec_meta(
                    id, initial_cash, cash, realized_pnl, kill_switch,
                    max_order_notional, max_position_notional, max_daily_loss,
                    max_gross_exposure, max_market_age_seconds, max_future_skew_seconds,
                    unrealized_pnl)
                   VALUES (1,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    _canonical(cash), _canonical(cash), "0", 0,
                    _canonical(Decimal(str(limits.max_order_notional))),
                    _canonical(Decimal(str(limits.max_position_notional))),
                    _canonical(Decimal(str(limits.max_daily_loss))),
                    _canonical(Decimal(str(limits.max_gross_exposure))),
                    _canonical(max_age), _canonical(skew), "0",
                ),
            )
            stored_policy = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
            _append_audit(conn, "account_initialized", None, {
                "cash": _canonical(cash), "live_execution": False, "broker_order_submitted": False,
                "journal_schema": JOURNAL_SCHEMA,
                "accounting_model": CLOSING_SETTLEMENT_MODEL,
                "risk_policy": {field: stored_policy[field] for field in _JOURNAL_POLICY_FIELDS},
            })
            _assert_ready(conn)
            _commit(conn)
        except Exception:
            _rollback(conn)
            raise
        finally:
            conn.close()
    return {"cash": _canonical(cash), "mode": "paper_only", "live_execution": False}


def set_kill_switch(active: object) -> dict[str, Any]:
    if active is not True and active is not False:
        raise ValueError("kill_switch_state_invalid")
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            hold_paper_authority(conn)
            _assert_ready(conn)
            conn.execute("UPDATE paper_exec_meta SET kill_switch=? WHERE id=1", (1 if active else 0,))
            seq, digest = _append_audit(conn, "kill_switch_set", None, {
                "active": active is True, "live_execution": False,
            })
            _assert_ready(conn)
            _commit(conn)
        except Exception:
            _rollback(conn)
            raise
        finally:
            conn.close()
    return {
        "kill_switch_active": active is True, "audit_seq": seq, "audit_hash": digest,
        "live_execution": False, "broker_order_submitted": False, "mode": "paper_only",
    }


def _pretrade_clock() -> str:
    """Wall clock for a broker submission. Callers do not supply this."""
    return datetime.now(timezone.utc).isoformat()


def _pretrade_monotonic() -> float:
    return monotonic_clock.monotonic()


def _symbol_mark_fresh(conn: sqlite3.Connection, account: sqlite3.Row, symbol: str, now: object) -> bool:
    row = conn.execute(
        "SELECT observed_at FROM paper_exec_marks WHERE symbol=?", (symbol,)
    ).fetchone()
    if row is None:
        return False
    return _fresh(account, row["observed_at"], now)


def _submission_exposures(conn, account, side, symbol, qty, price, now):
    """Position and gross a new order would add to, from the open book."""
    filled_notional, filled_gross = _book(conn, symbol, price)
    if side != "BUY":
        return filled_notional, filled_gross
    extra_symbol, extra_gross = _open_buy_exposure(conn, symbol, now)
    position = _finite_decimal(Fraction(filled_notional) + Fraction(extra_symbol))
    gross = _finite_decimal(Fraction(filled_gross) + Fraction(extra_gross))
    return _raise_buy_exposure(conn, account, symbol, price, position, gross, qty, now)


def _pretrade_inputs(
    account, *, side, symbol, qty, price, position, gross, now,
    kill_switch_active, market_data_fresh, risk_service_available, conn,
) -> dict[str, Any]:
    try:
        adverse, _loss_reason = _adverse_daily_pnl(
            conn, account, symbol=symbol, price=price, now=now,
        )
        adverse_text = None if adverse is None else _canonical(adverse)
    except Exception:  # noqa: BLE001 - a missing loss figure is recorded, not approved
        adverse_text = None
    return {
        "source": "paper_ledger",
        "symbol": symbol,
        "side": side,
        "quantity": _canonical(qty),
        "price": _canonical(price),
        "current_position_notional": _canonical(position),
        "current_gross_exposure": _canonical(gross),
        "daily_pnl": account["realized_pnl"],
        "adverse_daily_pnl": adverse_text,
        "kill_switch_active": kill_switch_active is not False,
        "persisted_kill_switch": bool(account["kill_switch"]),
        "market_data_fresh": market_data_fresh is True,
        "risk_service_available": risk_service_available is True,
        "max_order_notional": account["max_order_notional"],
        "max_position_notional": account["max_position_notional"],
        "max_daily_loss": account["max_daily_loss"],
        "max_gross_exposure": account["max_gross_exposure"],
        "daily_loss_basis": DAILY_LOSS_BASIS,
    }


def _exact_risk_material(conn, account, *, side, symbol, qty, price, fee,
                         position, gross, now, observed_at):
    """Exact-decimal material for the Rust risk veto, from the ledger.

    Cash/held are the actual ledger balances at decision time (the
    reserved-cash/quantity checks in submit/fill remain separate and
    unchanged). The reference mark is the independent stored mark;
    freshness age is measured on the caller's observation time. Any
    material that cannot be built exactly returns None, which the
    caller treats as a veto whenever the Rust bridge is configured
    or required.
    """
    bps = max_deviation_bps()
    if bps is None:
        return None
    held, _avg = _position(conn, symbol)
    mark_row = conn.execute(
        "SELECT price FROM paper_exec_marks WHERE symbol=?", (symbol,)
    ).fetchone()
    observed = _parse_time(observed_at)
    current = _parse_time(now)
    age_text = None
    if observed is not None and current is not None:
        delta = current - observed
        micros = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
        age_text = _canonical(Decimal(micros) / Decimal(1_000_000))
    return {
        "side": side,
        "quantity": _canonical(qty),
        "price": _canonical(price),
        "fee": _canonical(fee),
        "cash": account["cash"],
        "held_quantity": _canonical(held),
        "position_notional": _canonical(position),
        "gross_exposure": _canonical(gross),
        "max_order_notional": account["max_order_notional"],
        "max_position_notional": account["max_position_notional"],
        "max_gross_exposure": account["max_gross_exposure"],
        "mark_price": None if mark_row is None else mark_row["price"],
        "mark_age_seconds": age_text,
        "max_mark_age_seconds": account["max_market_age_seconds"],
        "max_future_skew_seconds": account["max_future_skew_seconds"],
        "max_deviation_bps": bps,
    }


def _decide_pretrade(
    conn, account, *, side, symbol, qty, price, position, gross, now,
    kill_switch_active, market_data_fresh, risk_service_available,
    as_of=None, fee: Decimal = Decimal("0"), observed_at: object = None,
) -> tuple[bool, str, bool, dict[str, Any]]:
    """One paper pre-trade decision: float gate, then the exact ledger veto.

    ``check_execution`` is the Python authority that matches the Rust kernel's
    shared vectors. The decimal veto adds the exact daily-loss and exposure
    checks the float kernel can round away. When the Rust exact-risk
    bridge is configured (or REQUIRED), the Rust exact-decimal veto
    additionally decides mark freshness, reference-price deviation and
    fill-time cash/position sufficiency; disagreement or a broken
    binary vetoes. An error from the float gate rejects. This does
    not submit an order.

    Host clock health is re-read here, at the one decision point every
    order-moving path (submit, working fill, broker authorize) passes
    through, instead of trusting each caller to bind it: submit bound
    the real reading, but fill bound ``clock_healthy=True`` outright
    and broker authorize bound nothing (the context default is
    healthy), so a degraded host clock blocked new internal orders
    yet still approved broker submissions and executed resting fills
    whose freshness windows are measured on that same clock. The
    bound context gate still applies inside ``check_execution``; this
    check only ever makes the decision stricter.
    """
    inputs = _pretrade_inputs(
        account, side=side, symbol=symbol, qty=qty, price=price,
        position=position, gross=gross, now=now, conn=conn,
        kill_switch_active=kill_switch_active,
        market_data_fresh=market_data_fresh,
        risk_service_available=risk_service_available,
    )
    try:
        clock_healthy = _clock_allows_orders()
    except Exception:  # noqa: BLE001 - an unreadable clock must fail closed
        clock_healthy = False
    inputs["clock_healthy"] = clock_healthy is True
    if clock_healthy is not True:
        return False, "clock_degraded", False, inputs
    from .paper_broker_reservations import accounting_pending, configured_inventory_reason
    if accounting_pending(conn):
        return False, "broker_fills_require_accounting", False, inputs
    inventory_reason = configured_inventory_reason(conn)
    if inventory_reason is not None:
        return False, inventory_reason, False, inputs
    decision = instrument_decision(symbol, price=price, quantity=qty, as_of=now)
    inputs.update(_instrument_audit_fields(decision))
    if not decision["ok"]:
        return False, decision["reason"], False, inputs
    try:
        position_float, gross_float = _risk_exposures_as_floats(side, qty, price, position, gross)
        approved, reason, limits_evaluated = check_execution(
            side=side, quantity=_as_float(qty), price=_as_float(price),
            current_position_notional=position_float,
            current_gross_exposure=gross_float,
            daily_pnl=_as_float(Decimal(account["realized_pnl"])),
            limits=_limits_from_row(account),
            kill_switch_active=kill_switch_active,
            market_data_fresh=market_data_fresh,
            risk_service_available=risk_service_available,
            symbol=symbol,
            as_of=as_of if isinstance(as_of, str) else None,
        )
    except TimeoutError:
        inputs["timeout"] = True
        inputs["error"] = "timeout"
        return False, "risk_service_unavailable", False, inputs
    except Exception:  # noqa: BLE001 - an unavailable risk check must fail closed
        inputs["error"] = "risk_check_failed"
        return False, "risk_service_unavailable", False, inputs
    if approved:
        exact_reason = _decimal_risk_reason(
            conn, account, side, symbol, qty, price, position, gross, now,
        )
        if exact_reason is not None:
            approved, reason = False, exact_reason
    if approved:
        # Rust exact-decimal authority (authorize/submit/fill all pass
        # through here). Unconfigured+not-required keeps legacy
        # Python-only behaviour and records that honestly.
        inputs["rust_exact_risk"] = rust_exact_risk_status()
        try:
            material = _exact_risk_material(
                conn, account, side=side, symbol=symbol, qty=qty,
                price=price, fee=fee, position=position, gross=gross,
                now=now, observed_at=observed_at,
            )
        except Exception:  # noqa: BLE001 - unbuildable material must not approve
            material = None
        if material is None:
            status = inputs["rust_exact_risk"]
            if status["configured"] or status["required"]:
                approved, reason = False, "rust_exact_risk_unavailable"
        else:
            vetoed, veto_reason = rust_exact_risk_veto(material)
            inputs["rust_exact_risk_reason"] = veto_reason
            if vetoed:
                approved, reason = False, veto_reason
    return approved, reason, limits_evaluated, inputs


def _closed_pretrade(reason: str = "risk_service_unavailable") -> dict[str, Any]:
    return {
        "approved": False, "reason": reason, "limits_evaluated": False,
        "inputs": {"source": "paper_ledger"}, "audit_seq": None,
        "live_execution": False, "broker_order_submitted": False,
    }


def broker_reservations_match(intents: list[tuple[str, dict, object]]) -> bool:
    """Refuse new sends until retained transport intents have canonical reserves.

    Legacy transport rows are recovered by explicit broker reconciliation. A
    missing row never means that a previously sent order ceased to exist.
    """
    from .paper_broker_reservations import read as read_reservation
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN")
            _assert_ready(conn, allow_broker_break=True)
            for binding, order, response in intents:
                prior = read_reservation(conn, order["client_order_id"])
                if (prior is None or prior["binding"] != binding or prior["order"] != order
                        or prior["response"] != response):
                    return False
            return True
        finally:
            conn.close()


def recover_broker_intent(control_db: str, client_order_id: str) -> dict | None:
    """Recover only the immutable intent, never permission for another POST."""
    from .paper_broker_reservations import broker_binding
    from .paper_broker_reservations import read as read_reservation
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN")
            _assert_ready(conn, allow_broker_break=True)
            prior = read_reservation(conn, client_order_id)
            if prior is None:
                return None
            if prior["binding"] != broker_binding(control_db, prior["order"]):
                raise ValueError("broker_reservation_conflict")
            return prior["order"]
        finally:
            conn.close()


def authorize_paper_submission(
    *, client_order_id: str, symbol: str, side: str, quantity: Decimal, price: Decimal,
    reservation_binding: str | None = None, broker_order: dict | None = None,
) -> dict[str, Any]:
    """Fail-closed pre-trade decision for one paper broker submission.

    Exposure, P&L, limits, the kill switch, and mark freshness are read from
    the paper ledger. Caller arguments are not accepted. A missing ledger, a
    check error, or a check that exceeds the in-process budget rejects the
    order. When a broker binding is supplied, approval and capacity reservation
    commit together before transport. This does not call a broker.
    """
    try:
        if not isinstance(client_order_id, str):
            raise ValueError("invalid_client_order_id")
        _refuse_live(False)
        _database()
    except Exception:  # noqa: BLE001 - no ledger means the check cannot run
        return _closed_pretrade()
    with _lock:
        conn = None
        try:
            conn = _connect()
            conn.execute("BEGIN IMMEDIATE")
            # Fencing: approval appends audit and may reserve capacity, so a
            # stale/foreign writer must fail closed (closed pre-trade below)
            # instead of approving under a superseded lease.
            hold_paper_authority(conn)
            _assert_ready(conn)
            from .paper_broker_reservations import read as read_reservation
            from .paper_broker_reservations import reserve
            if reservation_binding is not None:
                from .control_plane.broker import _saved_broker_order
                from .control_plane.database import digest
                _saved_broker_order({"order": broker_order, "fingerprint": digest(broker_order)},
                                    client_order_id)
                if (broker_order["symbol"].upper() != symbol.upper()
                        or broker_order["side"].upper() != side.upper()
                        or Decimal(broker_order["quantity"]) != quantity
                        or Decimal(broker_order["limit_price"]) != price):
                    return _closed_pretrade("broker_order_contract_required")
                prior = read_reservation(conn, client_order_id)
                if prior is not None:
                    if prior["binding"] != reservation_binding or prior["order"] != broker_order:
                        return _closed_pretrade("order_id_conflict")
                    return {**_closed_pretrade(), "approved": True,
                            "reason": "reservation_replay", "reservation_replay": True}
                if conn.execute("SELECT 1 FROM paper_exec_orders WHERE client_order_id=?",
                                (client_order_id,)).fetchone():
                    return _closed_pretrade("order_id_conflict")
            account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
            now = _pretrade_clock()
            normalized = _normalize_symbol(symbol)
            if not isinstance(side, str) or side.upper() not in ("BUY", "SELL"):
                raise ValueError("invalid_side")
            side_name = side.upper()
            catalog = instrument_decision(normalized, price=price, quantity=quantity, as_of=now)
            if not catalog["ok"]:
                approved, reason, evaluated = False, catalog["reason"], False
                inputs = {"source": "paper_ledger", "symbol": normalized}
                started = _pretrade_monotonic()
            else:
                fresh = _symbol_mark_fresh(conn, account, normalized, now)
                mark_row = conn.execute(
                    "SELECT observed_at FROM paper_exec_marks WHERE symbol=?",
                    (normalized,),
                ).fetchone()
                # An explicitly engaged operator switch blocks broker
                # approval too, not only internal fills: approval here is
                # what lets the paper broker submit (#348/T16).
                kill = effective_paper_kill_switch(
                    persisted=bool(account["kill_switch"]))
                position, gross = _submission_exposures(
                    conn, account, side_name, normalized, quantity, price, now,
                )
                started = _pretrade_monotonic()
                approved, reason, evaluated, inputs = _decide_pretrade(
                    conn, account, side=side_name, symbol=normalized,
                    qty=quantity, price=price, position=position, gross=gross, now=now,
                    kill_switch_active=kill, market_data_fresh=fresh,
                    risk_service_available=True, as_of=now,
                    observed_at=None if mark_row is None else mark_row["observed_at"],
                )
            if _pretrade_monotonic() - started > _PRETRADE_TIMEOUT_SECONDS:
                approved, reason, evaluated = False, "risk_service_unavailable", False
                inputs = {**inputs, "timeout": True}
            if approved and reservation_binding is not None:
                reserved_cash, reserved_sell = _reserved(conn)
                held, _average = _position(conn, normalized)
                if side_name == "BUY" and (
                    Fraction(quantity) * Fraction(price)
                    > Fraction(account["cash"]) - Fraction(reserved_cash)
                ):
                    approved, reason = False, "insufficient_paper_cash"
                elif side_name == "SELL" and (
                    Fraction(quantity) > Fraction(held)
                    - Fraction(reserved_sell.get(normalized, Decimal(0)))
                ):
                    approved, reason = False, "insufficient_paper_position"
            payload = {
                "approved": approved, "reason": reason, "limits_evaluated": evaluated,
                "inputs": inputs, "live_execution": False, "broker_order_submitted": False,
            }
            seq, _digest = _append_audit(conn, PRETRADE_RISK_EVENT, client_order_id, payload)
            if approved and reservation_binding is not None:
                reserve(conn, client_order_id, reservation_binding, broker_order)
            _assert_ready(conn)
            _commit(conn)
            return {
                "approved": approved, "reason": reason, "limits_evaluated": evaluated,
                "inputs": inputs, "audit_seq": seq,
                "live_execution": False, "broker_order_submitted": False,
            }
        except Exception:  # noqa: BLE001 - a broken ledger must not approve
            if conn is not None:
                try:
                    _rollback(conn)
                except sqlite3.Error:
                    pass
            return _closed_pretrade()
        finally:
            if conn is not None:
                conn.close()


def _stored_freshness_bounds(account: Any) -> tuple[float, float] | None:
    """Stored (max_age, max_skew) seconds, or None if the policy is unusable.

    A legacy or corrupt stored budget above the ceilings must fail closed
    everywhere it is read, not become float ``inf`` and pass every age.
    """
    try:
        raw_age = account["max_market_age_seconds"]
        raw_skew = account["max_future_skew_seconds"]
    except (KeyError, TypeError, IndexError):
        return None
    if any(isinstance(value, bool) or not isinstance(value, (str, int, Decimal))
           for value in (raw_age, raw_skew)):
        return None
    try:
        max_age = bounded_decimal(raw_age)
        skew = bounded_decimal(raw_skew)
    except ValueError:
        return None
    if not 0 < max_age <= MAX_MARKET_AGE_SECONDS:
        return None
    if not 0 <= skew <= MAX_FUTURE_SKEW_SECONDS:
        return None
    return float(max_age), float(skew)


def _fresh(account: sqlite3.Row, observed_at: object, now: object) -> bool:
    observed = _parse_time(observed_at)
    current = _parse_time(now)
    bounds = _stored_freshness_bounds(account)
    if observed is None or current is None or bounds is None:
        return False
    age = (current - observed).total_seconds()
    max_age, skew = bounds
    return -skew <= age <= max_age


def _execution_reject(side: str, qty: Decimal, px: Decimal, cost: Decimal, held: Decimal) -> str:
    if side == "BUY":
        return "insufficient_paper_cash"
    if qty <= held and Fraction(qty) * Fraction(px) < Fraction(cost):
        return "fee_exceeds_sell_proceeds"
    return "insufficient_paper_position"


def _submit_new_order(
    conn: sqlite3.Connection, *, key: str, symbol: str, side: str,
    qty: Decimal, px: Decimal, cost: Decimal, qty_s: str, px_s: str, fee_s: str,
    observed_at: object, now: object, risk_service_available: object,
    kill_switch_active: object, working: bool, simulate_crash: bool,
    origin_reference: str | None = None,
    strategy_id: str | None = None,
    reference_price: str | None = None,
    time_in_force: str = "day",
    venue: str = "",
) -> dict[str, Any]:
    from .paper_broker_reservations import read as read_reservation
    try:
        existing_reservation = read_reservation(conn, key)
    except ValueError as exc:
        # Reservations only exist under broker-valid identifiers, so a legacy
        # internal key outside that grammar cannot collide with one. Corrupt
        # reservation evidence still fails closed above.
        if str(exc) != "invalid_identifier":
            raise
        existing_reservation = None
    if existing_reservation is not None:
        raise ValueError("order_id_conflict")
    account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
    effective_kill = effective_paper_kill_switch(
        persisted=bool(account["kill_switch"]),
        caller_kill_claim=kill_switch_active)
    fresh = _fresh(account, observed_at, now)
    position_notional, gross = _submission_exposures(conn, account, side, symbol, qty, px, now)
    as_of = now if isinstance(now, str) else None
    decision = instrument_decision(symbol, price=px, quantity=qty, as_of=as_of)
    instrument_fields = _instrument_audit_fields(decision)
    reference_reason = (
        _reference_price_reason(conn, account, symbol, px, observed_at, now) if fresh else None
    )
    if not decision["ok"]:
        approved, reason, limits_evaluated = False, decision["reason"], False
        risk_inputs = {"source": "paper_ledger", "symbol": symbol}
    elif reference_reason is not None:
        approved, reason, limits_evaluated = False, _public_mark_reason(reference_reason), False
        risk_inputs = {"source": "paper_ledger", "symbol": symbol}
    else:
        approved, reason, limits_evaluated, risk_inputs = _decide_pretrade(
            conn, account, side=side, symbol=symbol, qty=qty, price=px,
            position=position_notional, gross=gross, now=now,
            kill_switch_active=effective_kill, market_data_fresh=fresh,
            risk_service_available=risk_service_available is True,
            as_of=as_of, fee=cost, observed_at=observed_at,
        )
    realized_delta = Decimal("0")
    filled_quantity = Decimal("0")
    leaves_quantity = Decimal("0")
    expires_at = ""
    execution_mode = "working" if working else "immediate"
    if not approved:
        status = "instrument_rejected" if reason in _INSTRUMENT_REASONS else "risk_rejected"
        state = order_transition("new", "rejected")
    else:
        reserved_cash, reserved_sell = _reserved(conn)
        held, _avg = _position(conn, symbol)
        available_cash = Fraction(account["cash"]) - Fraction(reserved_cash)
        available_qty = Fraction(held) - Fraction(reserved_sell.get(symbol, Decimal("0")))
        blocked = False
        if side == "BUY" and Fraction(qty) * Fraction(px) + Fraction(cost) > available_cash:
            blocked = True
        elif side == "SELL" and (qty > available_qty or Fraction(qty) * Fraction(px) < Fraction(cost)):
            blocked = True
        if blocked:
            status = "execution_rejected"
            reason = _execution_reject(side, qty, px, cost, held)
            state = order_transition("new", "rejected")
        elif working:
            deadline, session_reason = _day_session_expiry(now, venue)
            if session_reason is not None:
                status = "execution_rejected"
                reason = session_reason
                state = order_transition("new", "rejected")
            else:
                expires_at = deadline
                status = "accepted"
                state = order_transition("new", "accepted")
                leaves_quantity = qty
        else:
            applied = _persist_application(conn, account, symbol, side, qty, px, cost)
            if applied is None:
                status = "execution_rejected"
                reason = _execution_reject(side, qty, px, cost, held)
                state = order_transition("new", "rejected")
            else:
                realized_delta = applied
                status = "filled"
                order_transition("new", "accepted")
                state = order_transition("accepted", "filled")
                filled_quantity = qty
    payload = {
        "status": status, "reason": reason, "limits_evaluated": limits_evaluated,
        "state": state, "execution_mode": execution_mode,
        "symbol": symbol, "side": side, "quantity": qty_s, "price": px_s, "fee": fee_s,
        "created_at": now if isinstance(now, str) else "",
        "time_in_force": time_in_force, "expires_at": expires_at, "venue": venue,
        "live_execution": False, "broker_order_submitted": False,
        "risk_inputs": risk_inputs,
        **instrument_fields,
    }
    if origin_reference is not None:
        payload["origin_reference"] = origin_reference
    if strategy_id is not None:
        payload["strategy_id"] = strategy_id
    if reference_price is not None:
        # Server-derived arrival price (e.g. closed-candle close) for TCA
        # shortfall. It never changes fill economics, which use ``price``.
        payload["reference_price"] = reference_price
    audit_seq, digest = _append_audit(conn, "order_decided", key, payload)
    if status == "filled":
        conn.execute(
            """INSERT INTO paper_exec_fills(
                seq, client_order_id, client_fill_id, symbol, side, quantity, price, fee, realized_pnl)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (audit_seq, key, key, symbol, side, qty_s, px_s, fee_s, _canonical(realized_delta)),
        )
        _append_audit(conn, "fill_recorded", key, {
            "fill_seq": audit_seq, "client_fill_id": key, "risk_decision_id": digest,
            "realized_pnl": _canonical(realized_delta), "quantity": qty_s, "price": px_s,
            "symbol": symbol, "side": side, "fee": fee_s, "state": "filled",
            "live_execution": False, "broker_order_submitted": False,
            **instrument_fields,
        })
    created = now if isinstance(now, str) else ""
    conn.execute(
        """INSERT INTO paper_exec_orders(
            client_order_id, symbol, side, quantity, price, fee, status, reason,
            limits_evaluated, risk_decision_id, created_at, state, filled_quantity,
            leaves_quantity, execution_mode, time_in_force, expires_at, venue)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (key, symbol, side, qty_s, px_s, fee_s, status, reason,
         1 if limits_evaluated else 0, digest, created, state,
         _canonical(filled_quantity), _canonical(leaves_quantity), execution_mode,
         time_in_force, expires_at, venue),
    )
    _assert_ready(conn)
    if simulate_crash:
        raise RuntimeError("simulated_crash_before_commit")
    _commit(conn)
    stored = conn.execute(
        "SELECT * FROM paper_exec_orders WHERE client_order_id=?", (key,)
    ).fetchone()
    body = _public(stored, _latest_fill(conn, key), replay=False)
    body.update(instrument_fields)
    if strategy_id is not None:
        body["strategy_id"] = strategy_id
    if reference_price is not None:
        body["reference_price"] = reference_price
    return body


def submit_paper_order(
    *,
    client_order_id: Any,
    symbol: Any,
    side: Any,
    quantity: Any,
    price: Any,
    fee: Any = "0",
    observed_at: object = None,
    now: object = None,
    risk_service_available: object = True,
    kill_switch_active: object = False,
    live_execution: object = False,
    working: bool = False,
    simulate_crash: bool = False,
    origin_reference: str | None = None,
    strategy_id: Any = None,
    reference_price: Any = None,
    time_in_force: object = None,
    venue: object = None,
) -> dict[str, Any]:
    _refuse_live(live_execution)
    strategy = _strategy_id(strategy_id)
    tif = _normalize_time_in_force(time_in_force)
    bound_venue = _normalize_venue(venue)
    if origin_reference is not None and (
        not isinstance(origin_reference, str) or len(origin_reference) != 64
        or any(char not in "0123456789abcdef" for char in origin_reference)
    ):
        raise ValueError("invalid_paper_order_origin")
    if type(working) is not bool:
        raise ValueError("working_state_invalid")
    if not isinstance(client_order_id, str) or not 1 <= len(client_order_id.strip()) <= 128:
        raise ValueError("invalid_client_order_id")
    if not isinstance(symbol, str) or not 1 <= len(symbol.strip()) <= 64:
        raise ValueError("invalid_symbol")
    if not isinstance(side, str):
        raise ValueError("invalid_side")
    key = client_order_id.strip()
    normalized_symbol = symbol.strip().upper()
    normalized_side = side.upper()
    if normalized_side not in ("BUY", "SELL"):
        raise ValueError("invalid_side")
    if not normalized_symbol.isascii() or any(
        ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:/-" for ch in normalized_symbol
    ):
        raise ValueError("invalid_symbol")
    # Library-only: HTTP callers cannot assert their own arrival price.
    reference_s = (
        None if reference_price is None
        else _canonical(_number(reference_price, positive=True))
    )
    qty = _number(quantity, positive=True)
    px = _number(price, positive=True)
    cost = _number(fee)
    qty_s, px_s, fee_s = _canonical(qty), _canonical(px), _canonical(cost)
    injected_clock = now is not None
    if not injected_clock:
        from .control_plane.clock import server_receive_time
        now = server_receive_time().isoformat()
    orders_allowed = _clock_allows_orders()
    conflict = False
    result: dict[str, Any] | None = None
    clock_tokens = None
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            hold_paper_authority(conn)
            _assert_ready(conn)
            prior = conn.execute(
                "SELECT * FROM paper_exec_orders WHERE client_order_id=?", (key,)
            ).fetchone()
            if prior is not None:
                mode = "working" if working is True else "immediate"
                same = (
                    prior["symbol"], prior["side"], prior["quantity"], prior["price"], prior["fee"],
                    prior["execution_mode"],
                    _column(prior, "time_in_force", "day"), _column(prior, "venue", ""),
                ) == (normalized_symbol, normalized_side, qty_s, px_s, fee_s, mode, tif, bound_venue)
                same = same and _order_origin_reference(conn, prior) == origin_reference
                same = same and _order_strategy(conn, prior) == strategy
                same = same and _order_reference_price(conn, prior) == reference_s
                event = "idempotent_replay" if same else "idempotency_conflict"
                _append_audit(conn, event, key, {
                    "original_risk_decision_id": prior["risk_decision_id"],
                    "original_status": prior["status"],
                    "live_execution": False,
                    "broker_order_submitted": False,
                })
                _assert_ready(conn)
                _commit(conn)
                if not same:
                    conflict = True
                else:
                    result = _public(prior, _latest_fill(conn, key), replay=True)
                    if strategy is not None:
                        result["strategy_id"] = strategy
                    if reference_s is not None:
                        result["reference_price"] = reference_s
            else:
                account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
                provenance = _screen_symbol(
                    conn, normalized_symbol, observed_at, now,
                    injected=injected_clock, depth=False,
                )
                verdict = _timestamp_verdict(provenance, account, observed_at, now)
                clock_tokens = _bind_provenance(
                    provenance, clock_healthy=orders_allowed, verdict=verdict,
                )
                result = _submit_new_order(
                    conn, key=key, symbol=normalized_symbol, side=normalized_side,
                    qty=qty, px=px, cost=cost, qty_s=qty_s, px_s=px_s, fee_s=fee_s,
                    observed_at=observed_at, now=now,
                    risk_service_available=risk_service_available,
                    kill_switch_active=kill_switch_active,
                    working=working is True,
                    simulate_crash=simulate_crash,
                    origin_reference=origin_reference,
                    strategy_id=strategy,
                    reference_price=reference_s,
                    time_in_force=tif,
                    venue=bound_venue,
                )
        except Exception:
            _rollback(conn)
            raise
        finally:
            if clock_tokens is not None:
                _reset_provenance(clock_tokens)
            conn.close()
    if conflict:
        raise ValueError("idempotency_key_conflict")
    if result is None:
        raise RuntimeError("paper_order_result_missing")
    return result


def _text_id(value: Any, error: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 128:
        raise ValueError(error)
    return value.strip()


def _allocated_fee(order_fee: Decimal, leaves: Decimal, fill_qty: Decimal, charged: Decimal,
                   *, exact: bool = True) -> Decimal:
    remaining = (_finite_decimal(Fraction(order_fee) - Fraction(charged))
                 if exact else order_fee - charged)
    if remaining < 0:
        raise ValueError("fill_fee_exceeds_order")
    if fill_qty == leaves:
        return remaining
    if leaves <= 0:
        raise ValueError("invalid_fill_quantity")
    return (_average_cost_decimal(Fraction(remaining) * Fraction(fill_qty) / Fraction(leaves))
            if exact else remaining * fill_qty / leaves)


def _reject_fill(conn: sqlite3.Connection, key: str, event: str, payload: dict[str, Any]) -> None:
    _append_audit(conn, event, key, payload)
    _assert_ready(conn)
    _commit(conn)


def apply_paper_fill(
    *,
    client_order_id: Any,
    client_fill_id: Any,
    quantity: Any,
    price: Any = None,
    fee: Any = None,
    observed_at: object = None,
    now: object = None,
    live_execution: object = False,
    simulate_crash: bool = False,
) -> dict[str, Any]:
    """Fill some or all of an accepted paper order. A crash rolls the fill back."""
    return _apply_paper_fill(
        client_order_id=client_order_id, client_fill_id=client_fill_id,
        quantity=quantity, price=price, fee=fee, observed_at=observed_at, now=now,
        live_execution=live_execution, simulate_crash=simulate_crash,
    )


def _apply_paper_fill(
    *, client_order_id, client_fill_id, quantity, price=None, fee=None,
    observed_at=None, now=None, live_execution=False, simulate_crash=False,
    depth_context=None,
) -> dict[str, Any]:
    """Shared transaction; source provenance is library-only, never an HTTP field."""
    _refuse_live(live_execution)
    key = _text_id(client_order_id, "invalid_client_order_id")
    fill_id = _text_id(client_fill_id, "invalid_client_fill_id")
    fill_qty = _number(quantity, positive=depth_context is None)
    explicit_price = None if price is None else _number(price, positive=True)
    explicit_fee = None if fee is None else _number(fee)
    error: str | None = None
    result: dict[str, Any] | None = None
    depth_plan = None
    caller_supplied_now = now is not None
    clock_tokens = None
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            hold_paper_authority(conn)
            _assert_ready(conn)
            order = conn.execute(
                "SELECT * FROM paper_exec_orders WHERE client_order_id=?", (key,)
            ).fetchone()
            if order is None:
                raise ValueError("order_not_found")
            if depth_context is not None:
                from .paper_depth_execution import prepare, finish
                try:
                    depth_plan = prepare(conn, order, depth_context)
                except MarketDataRejected as exc:
                    _append_audit(conn, "market_observation_rejected", key, {
                        "symbol": exc.symbol,
                        "reason": exc.reason,
                        "source": "coinbase-exchange",
                        "live_execution": False,
                        "broker_order_submitted": False,
                    })
                    _assert_ready(conn)
                    _commit(conn)
                    raise _CommittedRejection(_public_mark_reason(exc.reason)) from exc
                receipt = depth_plan["receipt"]
                if depth_plan["replayed"] or receipt["outcome"] == "no_executable_liquidity":
                    if not depth_plan["replayed"]:
                        finish(conn, key, depth_plan)
                    stored_fill = conn.execute(
                        "SELECT * FROM paper_exec_fills WHERE client_fill_id=?", (receipt["fill_id"],)
                    ).fetchone() if receipt["fill_id"] else None
                    _assert_ready(conn)
                    if simulate_crash:
                        raise RuntimeError("simulated_crash_before_commit")
                    _commit(conn)
                    return {**_public(order, stored_fill, replay=depth_plan["replayed"]),
                            "depth": receipt, "execution_authorized": False}
                fill_qty = _number(receipt["quantity"], positive=True)
                explicit_price = _number(receipt["price"], positive=True)
                observed_at, now = depth_plan["observed_at"], depth_plan["now"]
            existing = conn.execute(
                "SELECT * FROM paper_exec_fills WHERE client_fill_id=?", (fill_id,)
            ).fetchone()
            if depth_context is not None and existing is not None:
                raise ValueError("depth_fill_id_already_used_without_plan")
            if existing is not None:
                price_s = existing["price"] if explicit_price is None else _canonical(explicit_price)
                fee_s = existing["fee"] if explicit_fee is None else _canonical(explicit_fee)
                same = (
                    existing["client_order_id"] == key
                    and existing["quantity"] == _canonical(fill_qty)
                    and existing["price"] == price_s
                    and existing["fee"] == fee_s
                )
                event = "idempotent_replay" if same else "idempotency_conflict"
                _append_audit(conn, event, key, {
                    "client_fill_id": fill_id,
                    "original_status": order["status"],
                    "live_execution": False,
                    "broker_order_submitted": False,
                })
                _assert_ready(conn)
                _commit(conn)
                if same:
                    result = _public(order, existing, replay=True)
                else:
                    error = "idempotency_key_conflict"
            else:
                account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
                exact = _closing_settlement_enabled(conn)
                leaves = Decimal(order["leaves_quantity"])
                limit = Decimal(order["price"])
                fill_px = limit if explicit_price is None else explicit_price
                charged = _charged_fee(conn, key)
                try:
                    fill_fee = (
                        _allocated_fee(Decimal(order["fee"]), leaves, fill_qty, charged, exact=exact)
                        if explicit_fee is None else explicit_fee
                    )
                except ValueError as exc:
                    fill_fee = Decimal("0")
                    problem = str(exc)
                else:
                    problem = None
                if problem is None and explicit_fee is not None:
                    remaining_fee = (_finite_decimal(Fraction(order["fee"]) - Fraction(charged))
                                     if exact else Decimal(order["fee"]) - charged)
                    if explicit_fee > remaining_fee:
                        problem = "fill_fee_exceeds_order"
                worse = (
                    (order["side"] == "BUY" and fill_px > limit)
                    or (order["side"] == "SELL" and fill_px < limit)
                )
                if problem is None and fill_qty > leaves:
                    problem = "invalid_fill_quantity"
                instrument_fields: dict[str, Any] = {}
                if problem is None:
                    decision = instrument_decision(
                        order["symbol"], price=fill_px, quantity=fill_qty,
                        as_of=now if isinstance(now, str) else None,
                    )
                    instrument_fields = _instrument_audit_fields(decision)
                    if not decision["ok"]:
                        problem = decision["reason"]
                if problem is None and worse:
                    problem = "fill_price_exceeds_limit"
                if now is None:
                    from .control_plane.clock import server_receive_time
                    now = server_receive_time().isoformat()
                if clock_tokens is None:
                    provenance = _screen_symbol(
                        conn, order["symbol"], observed_at, now,
                        injected=caller_supplied_now, depth=depth_plan is not None,
                    )
                    verdict = _timestamp_verdict(provenance, account, observed_at, now)
                    clock_tokens = _bind_provenance(
                        provenance, clock_healthy=_clock_allows_orders(),
                        verdict=verdict,
                    )
                else:
                    verdict = None
                if problem is None and verdict == "timestamp_untrusted":
                    problem = "timestamp_untrusted"
                if problem is None and bool(account["kill_switch"]):
                    problem = "kill_switch_active"
                fresh = _fresh(account, observed_at, now)
                if problem is None and not fresh:
                    problem = "stale_market_data"
                if _expire_if_due(conn, order, now):
                    problem = "order_expired"
                elif order["state"] not in OPEN_ORDER_STATES:
                    problem = "invalid_order_transition"
                elif problem is None and fresh:
                    screened = _reference_price_reason(
                        conn, account, order["symbol"], fill_px, observed_at, now,
                    )
                    if screened is not None:
                        problem = _public_mark_reason(screened)
                if problem is None:
                    problem = _fill_risk_reason(
                        conn, account, order, fill_qty, fill_px, now, market_data_fresh=fresh,
                        fee=fill_fee, observed_at=observed_at,
                    )
                if problem is not None:
                    event = (
                        "invalid_order_transition"
                        if problem == "invalid_order_transition" else "fill_rejected"
                    )
                    _reject_fill(conn, key, event, {
                        "client_fill_id": fill_id, "reason": problem,
                        "state": "expired" if problem == "order_expired" else order["state"],
                        "live_execution": False, "broker_order_submitted": False,
                        **instrument_fields,
                    })
                    error = problem
                else:
                    try:
                        new_leaves = (_finite_decimal(Fraction(leaves) - Fraction(fill_qty))
                                      if exact else leaves - fill_qty)
                        target = "filled" if new_leaves == 0 else "partially_filled"
                        order_transition(order["state"], target)
                    except ValueError:
                        _reject_fill(conn, key, "invalid_order_transition", {
                            "client_fill_id": fill_id,
                            "from": order["state"], "to": "filled",
                            "live_execution": False, "broker_order_submitted": False,
                        })
                        error = "invalid_order_transition"
                    else:
                        realized = _persist_application(
                            conn, account, order["symbol"], order["side"], fill_qty, fill_px, fill_fee,
                        )
                        if realized is None:
                            reason = _execution_reject(
                                order["side"], fill_qty, fill_px, fill_fee,
                                _position(conn, order["symbol"])[0],
                            )
                            _reject_fill(conn, key, "fill_rejected", {
                                "client_fill_id": fill_id, "reason": reason,
                                "state": order["state"],
                                "live_execution": False, "broker_order_submitted": False,
                            })
                            error = reason
                        else:
                            new_filled = (_finite_decimal(Fraction(order["filled_quantity"]) + Fraction(fill_qty))
                                          if exact else Decimal(order["filled_quantity"]) + fill_qty)
                            previous = conn.execute(
                                "SELECT seq FROM paper_exec_audit ORDER BY seq DESC LIMIT 1"
                            ).fetchone()
                            fill_seq = 1 if previous is None else int(previous["seq"]) + 1
                            qty_s = _canonical(fill_qty)
                            px_s = _canonical(fill_px)
                            fee_s = _canonical(fill_fee)
                            _append_audit(conn, "fill_recorded", key, {
                                "fill_seq": fill_seq, "client_fill_id": fill_id,
                                "risk_decision_id": order["risk_decision_id"],
                                "realized_pnl": _canonical(realized),
                                "quantity": qty_s, "price": px_s, "state": target,
                                "symbol": order["symbol"], "side": order["side"], "fee": fee_s,
                                "live_execution": False, "broker_order_submitted": False,
                                **instrument_fields,
                                **({"depth_origin": {"plan_id": depth_plan["receipt"]["plan_id"],
                                    "book_sha256": depth_plan["receipt"]["book_sha256"]}}
                                   if depth_plan else {}),
                            })
                            conn.execute(
                                """INSERT INTO paper_exec_fills(
                                    seq, client_order_id, client_fill_id, symbol, side,
                                    quantity, price, fee, realized_pnl)
                                   VALUES (?,?,?,?,?,?,?,?,?)""",
                                (fill_seq, key, fill_id, order["symbol"], order["side"],
                                 qty_s, px_s, fee_s, _canonical(realized)),
                            )
                            conn.execute(
                                """UPDATE paper_exec_orders
                                   SET status=?, state=?, filled_quantity=?, leaves_quantity=?
                                   WHERE client_order_id=?""",
                                (target, target, _canonical(new_filled), _canonical(new_leaves), key),
                            )
                            if depth_plan is not None:
                                finish(conn, key, depth_plan)
                            _assert_ready(conn)
                            if simulate_crash:
                                raise RuntimeError("simulated_crash_before_commit")
                            _commit(conn)
                            stored = conn.execute(
                                "SELECT * FROM paper_exec_orders WHERE client_order_id=?", (key,)
                            ).fetchone()
                            stored_fill = conn.execute(
                                "SELECT * FROM paper_exec_fills WHERE client_fill_id=?", (fill_id,)
                            ).fetchone()
                            result = _public(stored, stored_fill, replay=False)
                            if depth_plan is not None:
                                result.update(depth=depth_plan["receipt"], execution_authorized=False)
        except _CommittedRejection as exc:
            error = exc.reason
        except Exception:
            _rollback(conn)
            raise
        finally:
            if clock_tokens is not None:
                _reset_provenance(clock_tokens)
            conn.close()
    if error is not None:
        raise ValueError(error)
    if result is None:
        raise RuntimeError("paper_fill_result_missing")
    return result


def cancel_paper_order(
    *,
    client_order_id: Any,
    live_execution: object = False,
    simulate_crash: bool = False,
    now: object = None,
) -> dict[str, Any]:
    """Cancel the remainder of an open paper order. A second cancel replays.

    ``now`` is the decision clock. A day order whose session has already ended
    expires instead, and the cancel is refused.
    """
    _refuse_live(live_execution)
    key = _text_id(client_order_id, "invalid_client_order_id")
    error: str | None = None
    result: dict[str, Any] | None = None
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            hold_paper_authority(conn)
            _assert_ready(conn)
            order = conn.execute(
                "SELECT * FROM paper_exec_orders WHERE client_order_id=?", (key,)
            ).fetchone()
            if order is None:
                raise ValueError("order_not_found")
            if order["state"] == "cancelled":
                _append_audit(conn, "cancel_replay", key, {
                    "original_status": order["status"],
                    "filled_quantity": order["filled_quantity"],
                    "live_execution": False, "broker_order_submitted": False,
                })
                _assert_ready(conn)
                _commit(conn)
                result = _public(order, _latest_fill(conn, key), replay=True)
            elif _expire_if_due(conn, order, now):
                _append_audit(conn, "cancel_rejected", key, {
                    "from": "expired", "to": "cancelled", "reason": "order_expired",
                    "live_execution": False, "broker_order_submitted": False,
                })
                _assert_ready(conn)
                _commit(conn)
                error = "order_expired"
            else:
                try:
                    order_transition(order["state"], "cancelled")
                except ValueError:
                    _append_audit(conn, "invalid_order_transition", key, {
                        "from": order["state"], "to": "cancelled",
                        "live_execution": False, "broker_order_submitted": False,
                    })
                    _assert_ready(conn)
                    _commit(conn)
                    error = "invalid_order_transition"
                else:
                    conn.execute(
                        """UPDATE paper_exec_orders
                           SET status='cancelled', state='cancelled', leaves_quantity='0'
                           WHERE client_order_id=?""",
                        (key,),
                    )
                    _append_audit(conn, "order_cancelled", key, {
                        "filled_quantity": order["filled_quantity"],
                        "released_quantity": order["leaves_quantity"],
                        "live_execution": False, "broker_order_submitted": False,
                    })
                    _assert_ready(conn)
                    if simulate_crash:
                        raise RuntimeError("simulated_crash_before_commit")
                    _commit(conn)
                    stored = conn.execute(
                        "SELECT * FROM paper_exec_orders WHERE client_order_id=?", (key,)
                    ).fetchone()
                    result = _public(stored, _latest_fill(conn, key), replay=False)
        except Exception:
            _rollback(conn)
            raise
        finally:
            conn.close()
    if error is not None:
        raise ValueError(error)
    if result is None:
        raise RuntimeError("paper_cancel_result_missing")
    return result


def expire_paper_orders(*, now: object = None, simulate_crash: bool = False) -> dict[str, Any]:
    """Expire resting day orders whose session has ended at ``now``.

    The clock is injected. A second call at the same instant writes nothing.
    Partial fills stay on the order. The unfilled quantity is no longer
    reserved cash or shares, and the order cannot fill or reopen.
    """
    _refuse_live(False)
    as_of = _clock_text(now)
    expired: list[str] = []
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            _assert_ready(conn)
            rows = conn.execute(
                """SELECT * FROM paper_exec_orders
                   WHERE state IN ('accepted', 'partially_filled')
                   ORDER BY client_order_id"""
            ).fetchall()
            due = [order for order in rows if _resting_day_expired(order, as_of)]
            if due:
                # Mutating: hold (or take over an expired lease) first.
                hold_paper_authority(conn)
            else:
                # No-op call writes nothing, not even a lease renewal, but
                # a live foreign writer is still fenced out.
                assert_paper_authority(conn)
            for order in due:
                _expire_open_order(conn, order, as_of=as_of)
                expired.append(order["client_order_id"])
            _assert_ready(conn)
            if simulate_crash:
                raise RuntimeError("simulated_crash_before_commit")
            _commit(conn)
        except Exception:
            _rollback(conn)
            raise
        finally:
            conn.close()
    return {
        "expired": expired, "as_of": as_of, "live_execution": False,
        "broker_order_submitted": False, "mode": "paper_only",
    }


def _normalize_symbol(symbol: Any) -> str:
    if not isinstance(symbol, str) or not 1 <= len(symbol.strip()) <= 64:
        raise ValueError("invalid_symbol")
    normalized = symbol.strip().upper()
    if not normalized.isascii() or any(
        ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:/-" for ch in normalized
    ):
        raise ValueError("invalid_symbol")
    return normalized


def _jump_multiple(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("invalid_jump_threshold")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid_jump_threshold") from exc
    if not number.is_finite() or number < 1 or number > Decimal("1000000"):
        raise ValueError("invalid_jump_threshold")
    return number


def _public_mark_reason(reason: str) -> str:
    """Keep the paper book's existing stale-mark reason for callers."""
    if reason in {"stale_observation", "future_receipt"}:
        return "stale_market_data"
    return reason


def _event_ms(value: datetime) -> int:
    return int((value - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() * 1000)


def _load_mark_cursor(conn: sqlite3.Connection, symbol: str) -> MarkCursor | None:
    row = conn.execute(
        "SELECT price, observed_at FROM paper_exec_marks WHERE symbol=?", (symbol,)
    ).fetchone()
    if row is None:
        return None
    quality = conn.execute(
        """SELECT source, sequence, event_time_ms, gap_open
           FROM paper_exec_mark_quality WHERE symbol=?""",
        (symbol,),
    ).fetchone()
    event = _parse_time(row["observed_at"])
    source = "paper-ledger"
    sequence = None
    gap_open = False
    if quality is not None:
        event = datetime.fromtimestamp(int(quality["event_time_ms"]) / 1000, timezone.utc)
        source = quality["source"]
        sequence = None if quality["sequence"] is None else int(quality["sequence"])
        gap_open = bool(quality["gap_open"])
    if event is None:
        return None
    return MarkCursor(
        price=Decimal(row["price"]), event_time=event, sequence=sequence,
        gap_open=gap_open, source=source,
    )


def _save_mark_cursor(
    conn: sqlite3.Connection, symbol: str, source: str, event_ms: int,
    sequence: int | None, *, clear_gap: bool,
) -> None:
    conn.execute(
        """INSERT INTO paper_exec_mark_quality(symbol, source, sequence, event_time_ms, gap_open)
           VALUES (?,?,?,?,0)
           ON CONFLICT(symbol) DO UPDATE SET
             source=excluded.source,
             event_time_ms=excluded.event_time_ms,
             sequence=COALESCE(excluded.sequence, paper_exec_mark_quality.sequence),
             gap_open=CASE
               WHEN ? THEN 0
               WHEN excluded.sequence IS NULL THEN paper_exec_mark_quality.gap_open
               ELSE 0
             END""",
        (symbol, source, sequence, event_ms, 1 if clear_gap else 0),
    )


def _latch_mark_gap(conn: sqlite3.Connection, symbol: str) -> None:
    conn.execute(
        "UPDATE paper_exec_mark_quality SET gap_open=1 WHERE symbol=?", (symbol,)
    )


def _parse_mark_input(symbol: Any, value: Any, observed_at: object, now: object) -> dict[str, Any]:
    """Normalize one mark. Caller freshness flags are ignored."""
    source = "paper-ledger"
    event_raw: object = observed_at
    received_raw: object = observed_at
    available_raw: object | None = None
    sequence = None
    bid = ask = None
    resync = False
    if isinstance(value, dict):
        if "price" not in value:
            raise ValueError("invalid_marks")
        price = _number(value.get("price"), positive=True)
        supplied = value.get("source", source)
        if not isinstance(supplied, str):
            raise ValueError("invalid_marks")
        source = supplied.strip()
        if isinstance(value.get("event_time"), str):
            event_raw = value["event_time"]
        if "received_time" in value:
            received_raw = value["received_time"]
        else:
            # The book received the observation at the injected clock.
            received_raw = now
        if "available_time" in value:
            available_raw = value["available_time"]
        if "sequence" in value:
            sequence = value["sequence"]
        if "bid" in value:
            bid = _number(value["bid"], positive=True)
        if "ask" in value:
            ask = _number(value["ask"], positive=True)
        if "resync" in value:
            if type(value["resync"]) is not bool:
                raise ValueError("invalid_marks")
            resync = value["resync"]
        stored = event_raw if isinstance(event_raw, str) else ""
    else:
        price = _number(value, positive=True)
        stored = observed_at if isinstance(observed_at, str) else ""
    event = _parse_time(event_raw)
    return {
        "symbol": _normalize_symbol(symbol),
        "price": price,
        "source": source,
        "event": event,
        "received": _parse_time(received_raw),
        "available": _parse_time(available_raw) if available_raw is not None else event,
        "sequence": sequence,
        "bid": bid,
        "ask": ask,
        "resync": resync,
        "stored_at": stored,
    }


def _screen_observation(
    conn: sqlite3.Connection,
    account: sqlite3.Row,
    item: dict[str, Any],
    *,
    now: object,
    max_jump_multiple: Decimal,
    enforce_sequence: bool,
    enforce_time_order: bool,
) -> tuple[bool, str]:
    clock = _parse_time(now)
    bounds = _stored_freshness_bounds(account)
    if clock is None or item["event"] is None or item["received"] is None \
            or bounds is None:
        return False, "invalid_timestamp"
    return admit_market_observation(
        symbol=item["symbol"],
        price=item["price"],
        source=item["source"],
        event_time=item["event"],
        received_time=item["received"],
        available_time=item["available"],
        now=clock,
        max_age_seconds=bounds[0],
        max_future_skew_seconds=bounds[1],
        previous=_load_mark_cursor(conn, item["symbol"]),
        sequence=item["sequence"],
        bid=item["bid"],
        ask=item["ask"],
        resync=item["resync"],
        max_jump_multiple=max_jump_multiple,
        enforce_sequence=enforce_sequence,
        enforce_time_order=enforce_time_order,
    )


def _reference_price_reason(
    conn: sqlite3.Connection, account: sqlite3.Row, symbol: str, price: Decimal,
    observed_at: object, now: object,
) -> str | None:
    """Screen a fill or order reference. It does not move the mark cursor."""
    item = {
        "symbol": symbol,
        "price": price,
        "source": "paper-ledger",
        "event": _parse_time(observed_at),
        "received": _parse_time(observed_at),
        "available": _parse_time(observed_at),
        "sequence": None,
        "bid": None,
        "ask": None,
        "resync": False,
    }
    ok, reason = _screen_observation(
        conn, account, item, now=now,
        max_jump_multiple=DEFAULT_MAX_MARK_JUMP_MULTIPLE,
        enforce_sequence=False, enforce_time_order=False,
    )
    return None if ok else reason


def _store_mark(
    conn: sqlite3.Connection, symbol: str, price: Decimal, observed_at: str,
    *, source: str, event: datetime, sequence: int | None, clear_gap: bool,
) -> None:
    conn.execute(
        """INSERT INTO paper_exec_marks(symbol, price, observed_at) VALUES (?,?,?)
           ON CONFLICT(symbol) DO UPDATE SET
           price=excluded.price, observed_at=excluded.observed_at""",
        (symbol, _canonical(price), observed_at),
    )
    _save_mark_cursor(conn, symbol, source, _event_ms(event), sequence, clear_gap=clear_gap)


def mark_to_market(
    marks: Any, *, observed_at: object, now: object = None, max_jump_multiple: object = None,
) -> dict[str, Any]:
    """Store marks that pass the data-quality gates. This does not trade.

    Freshness is the age of the exchange and receive timestamps at ``now``.
    ``now`` is an injected server clock for tests and in-process callers.
    HTTP does not pass it. Receive time is stamped here when it is omitted.
    A rejected observation leaves the last good mark in place and is audited.
    """
    _refuse_live(False)
    injected_clock = now is not None
    if not injected_clock:
        from .control_plane.clock import server_receive_time
        now = server_receive_time().isoformat()
    if not isinstance(marks, dict) or not marks:
        raise ValueError("invalid_marks")
    multiple = (
        DEFAULT_MAX_MARK_JUMP_MULTIPLE if max_jump_multiple is None
        else _jump_multiple(max_jump_multiple)
    )
    parsed = [
        _parse_mark_input(symbol, value, observed_at, now) for symbol, value in marks.items()
    ]
    stored_times = {item["stored_at"] for item in parsed}
    if len(stored_times) != 1:
        raise ValueError("invalid_marks")
    observed = parsed[0]["stored_at"]
    as_of = observed if isinstance(observed, str) else None
    catalog: dict[str, dict[str, Any]] = {}
    for item in parsed:
        decision = instrument_decision(item["symbol"], price=item["price"], as_of=as_of)
        if not decision["ok"]:
            raise ValueError(decision["reason"])
        catalog[item["symbol"]] = decision
    error: str | None = None
    tokens = None
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            hold_paper_authority(conn)
            _assert_ready(conn)
            account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
            provenance = _screen_symbols(
                conn, [item["symbol"] for item in parsed], observed_at, now,
                injected=injected_clock, depth=False,
            )
            verdict = _timestamp_verdict(provenance, account, observed_at, now)
            tokens = _bind_provenance(provenance, clock_healthy=True, verdict=verdict)
            screened: list[tuple[dict[str, Any], bool, str]] = []
            for item in parsed:
                ok, reason = _screen_observation(
                    conn, account, item, now=now, max_jump_multiple=multiple,
                    enforce_sequence=True,                     enforce_time_order=True,
                )
                screened.append((item, ok, reason))
            if any(not ok for _, ok, _reason in screened):
                for item, ok, reason in screened:
                    if ok:
                        continue
                    _append_audit(conn, "market_observation_rejected", None, {
                        "symbol": item["symbol"],
                        "reason": reason,
                        "source": item["source"],
                        "live_execution": False,
                        "broker_order_submitted": False,
                    })
                    if reason == "sequence_gap":
                        _latch_mark_gap(conn, item["symbol"])
                _assert_ready(conn)
                _commit(conn)
                error = next(reason for _item, ok, reason in screened if not ok)
            elif verdict == "timestamp_untrusted":
                raise ValueError("timestamp_untrusted")
            else:
                accepted = {item["symbol"]: item["price"] for item, _ok, _reason in screened}
                held = {
                    row["symbol"] for row in conn.execute("SELECT symbol FROM paper_exec_positions")
                }
                merged = _marks(conn)
                merged.update(accepted)
                missing = sorted(symbol for symbol in held if symbol not in merged)
                if missing:
                    raise ValueError("mark_required")
                for item, _ok, _reason in screened:
                    _store_mark(
                        conn, item["symbol"], item["price"], observed,
                        source=item["source"], event=item["event"],
                        sequence=item["sequence"] if isinstance(item["sequence"], int) and not isinstance(item["sequence"], bool) else None,
                        clear_gap=isinstance(item["sequence"], int) and not isinstance(item["sequence"], bool),
                    )
                _refresh_unrealized(conn)
                _append_audit(conn, "mark_to_market", None, {
                    "marks": {
                        item["symbol"]: _canonical(item["price"])
                        for item, _ok, _reason in sorted(screened, key=lambda row: row[0]["symbol"])
                    },
                    "observed_at": observed,
                    "instrument_master_version": next(iter(catalog.values()))["catalog_version"],
                    "instrument_versions": {
                        symbol: catalog[symbol]["instrument_version"] for symbol in sorted(catalog)
                    },
                    "live_execution": False, "broker_order_submitted": False,
                })
                _assert_ready(conn)
                _commit(conn)
            unrealized = conn.execute(
                "SELECT unrealized_pnl FROM paper_exec_meta WHERE id=1"
            ).fetchone()["unrealized_pnl"]
        except Exception:
            _rollback(conn)
            raise
        finally:
            if tokens is not None:
                _reset_provenance(tokens)
            conn.close()
    if error is not None:
        raise ValueError(_public_mark_reason(error))
    return {
        "unrealized_pnl": unrealized,
        "live_execution": False, "broker_order_submitted": False, "mode": "paper_only",
    }


def _money_field(name: str, expected: Decimal, recorded: Decimal) -> dict[str, Any]:
    return {
        "field": name,
        "expected": _canonical(expected),
        "recorded": _canonical(recorded),
        "match": expected == recorded,
    }


def _build_reconciliation_report(conn: sqlite3.Connection, account: sqlite3.Row) -> dict[str, Any]:
    breaks = _reconcile_breaks(conn)
    try:
        cash, realized, positions = _recompute(conn)
        unmarked: list[str] = []
        expected_unrealized, unmarked = _expected_unrealized(
            positions, _marks(conn), exact=_closing_settlement_enabled(conn))
    except _CORRUPT_BOOK_ERRORS:
        cash = realized = expected_unrealized = None
        positions = {}
        unmarked = []
    try:
        recorded_positions = {
            row["symbol"]: (Decimal(row["quantity"]), Decimal(row["average_cost"]))
            for row in conn.execute("SELECT * FROM paper_exec_positions")
        }
        recorded_unrealized = Decimal(account["unrealized_pnl"])
        recorded_cash = Decimal(account["cash"])
        recorded_realized = Decimal(account["realized_pnl"])
        if not all(value.is_finite() for value in (
                recorded_unrealized, recorded_cash, recorded_realized)):
            raise ValueError("non_finite_recorded_balance")
        if any(not qty.is_finite() or not avg.is_finite()
               for qty, avg in recorded_positions.values()):
            raise ValueError("non_finite_recorded_position")
    except _CORRUPT_BOOK_ERRORS:
        # A corrupt recorded balance is a failed reconciliation with the
        # corrupt_book break, never an exception escaping the report.
        if "corrupt_book" not in breaks:
            breaks = [*breaks, "corrupt_book"]
        cash = realized = expected_unrealized = None
        positions = {}
        recorded_positions = {}
        recorded_unrealized = recorded_cash = recorded_realized = Decimal("0")
        unmarked = []
    position_rows = []
    if cash is not None:
        for symbol in sorted(set(positions) | set(recorded_positions)):
            expected = positions.get(symbol)
            recorded = recorded_positions.get(symbol)
            position_rows.append({
                "symbol": symbol,
                "expected_quantity": None if expected is None else _canonical(expected[0]),
                "recorded_quantity": None if recorded is None else _canonical(recorded[0]),
                "expected_average_cost": None if expected is None else _canonical(expected[1]),
                "recorded_average_cost": None if recorded is None else _canonical(recorded[1]),
                "match": expected == recorded,
            })
    fields = []
    if cash is None or realized is None or expected_unrealized is None:
        mismatches = [{"field": "ledger", "expected": "recomputable", "recorded": "recompute_failed"}]
    else:
        fields = [
            _money_field("cash", cash, recorded_cash),
            _money_field("realized_pnl", realized, recorded_realized),
            _money_field("unrealized_pnl", expected_unrealized, recorded_unrealized),
        ]
        mismatches = [row for row in fields if not row["match"]]
        mismatches.extend(
            {"field": f"position:{row['symbol']}", "expected": row["expected_quantity"],
             "recorded": row["recorded_quantity"]}
            for row in position_rows if not row["match"]
        )
    open_orders = [
        {
            "client_order_id": row["client_order_id"], "symbol": row["symbol"],
            "side": row["side"], "state": row["state"],
            "filled_quantity": row["filled_quantity"], "leaves_quantity": row["leaves_quantity"],
            "time_in_force": _column(row, "time_in_force", "day"),
            "expires_at": _column(row, "expires_at", ""),
        }
        for row in conn.execute(
            """SELECT * FROM paper_exec_orders
               WHERE state IN ('accepted', 'partially_filled')
               ORDER BY client_order_id"""
        )
    ]
    return {
        "initialized": True,
        "passed": not breaks,
        "breaks": breaks,
        "mismatches": mismatches,
        "fields": fields,
        "positions": position_rows,
        "warnings": [f"unmarked:{symbol}" for symbol in unmarked],
        "open_orders": open_orders,
        "daily_loss_basis": DAILY_LOSS_BASIS,
        "live_execution": False,
        "broker_order_submitted": False,
        "mode": "paper_only",
        "journal_binding": _journal_schema(conn),
    }


def _broker_tolerances() -> dict[str, str]:
    return {
        "quantity": _canonical(BROKER_QUANTITY_TOLERANCE),
        "cash": _canonical(BROKER_CASH_TOLERANCE),
        "buying_power": _canonical(BROKER_BUYING_POWER_TOLERANCE),
        "snapshot_max_age_seconds": _canonical(BROKER_SNAPSHOT_MAX_AGE_SECONDS),
        "snapshot_max_future_skew_seconds": _canonical(BROKER_SNAPSHOT_MAX_FUTURE_SKEW_SECONDS),
    }


def broker_book_digest(document: dict[str, Any]) -> str:
    """Digest of a broker book with the ``digest`` field removed."""
    if not isinstance(document, dict):
        raise ValueError("snapshot_unverifiable")
    body = {key: value for key, value in document.items() if key != "digest"}
    return hashlib.sha256(_canon_json(body).encode()).hexdigest()


def _string_tree(value: object) -> bool:
    pending: list[tuple[object, int]] = [(value, 0)]
    seen = 0
    while pending:
        node, depth = pending.pop()
        seen += 1
        if seen > 100_000 or depth > 32:
            return False
        if isinstance(node, dict):
            if any(not isinstance(key, str) for key in node):
                return False
            pending.extend((item, depth + 1) for item in node.values())
        elif isinstance(node, list):
            pending.extend((item, depth + 1) for item in node)
        elif not isinstance(node, str):
            return False
    return True


def _money_string(value: object, *, positive: bool) -> Decimal:
    if not isinstance(value, str):
        raise ValueError("decimal_string_required")
    return _number(value, positive=positive)


def _signed_money(value: object) -> Decimal:
    """Exact decimal string, including zero and negative balances."""
    if not isinstance(value, str):
        raise ValueError("decimal_string_required")
    return bounded_decimal(value)


def _parse_side(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid_side")
    side = value.strip().upper()
    if side not in {"BUY", "SELL"}:
        raise ValueError("invalid_side")
    return side


def _exceeds(left: Decimal, right: Decimal, tolerance: Decimal) -> bool:
    return abs(Fraction(left) - Fraction(right)) > Fraction(tolerance)


def _broker_json(raw: str) -> object:
    """Bound recorded broker evidence before it can affect the risk gate."""
    from .control_plane.database import canonical

    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 1_048_576:
        raise ValueError("snapshot_unverifiable")
    parsed = json.loads(raw)
    # Reuse the control-plane depth/node/finite-JSON limits. Parser recursion
    # and encoding errors are refused by each source loader, like bad JSON.
    canonical(parsed)
    return parsed


def _read_json_document(path: str) -> tuple[object | None, str | None]:
    file = Path(path)
    try:
        if not file.is_file():
            return None, "snapshot_missing"
        with file.open("rb") as source:
            raw = source.read(1_048_577)
    except OSError:
        return None, "snapshot_unverifiable"
    if len(raw) > 1_048_576:
        return None, "snapshot_unverifiable"
    try:
        return _broker_json(raw.decode("utf-8")), None
    except (UnicodeError, ValueError, RecursionError):
        return None, "snapshot_unverifiable"


def _read_control_body(
    path: str, collection: str, key: str | None,
) -> tuple[list[str] | None, str | None]:
    """Read stored control-plane JSON bodies. Does not create the database."""
    file = Path(path)
    if not file.is_file():
        return None, "snapshot_missing" if key is not None else "snapshot_unverifiable"
    connection = None
    try:
        connection = sqlite3.connect(
            file.resolve().as_uri() + "?mode=ro", uri=True, timeout=15,
        )
        if key is None:
            rows = connection.execute(
                "SELECT body FROM cp_documents WHERE collection=? ORDER BY id",
                (collection,),
            ).fetchall()
            return [row[0] for row in rows], None
        row = connection.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id=?",
            (collection, key),
        ).fetchone()
    except sqlite3.Error:
        return None, "snapshot_unverifiable"
    finally:
        if connection is not None:
            connection.close()
    if row is None:
        return None, "snapshot_missing"
    return [row[0]], None


def _load_broker_document() -> tuple[object | None, str | None]:
    path = os.getenv("OSIRIS_PAPER_BROKER_SNAPSHOT", "")
    if path:
        return _read_json_document(path)
    control = os.getenv("OSIRIS_CONTROL_DB", "")
    if not control:
        return None, "snapshot_missing"
    bodies, reason = _read_control_body(control, "broker-book", "account")
    if reason is not None or not bodies:
        return None, reason or "snapshot_missing"
    try:
        return _broker_json(bodies[0]), None
    except (UnicodeError, ValueError, RecursionError):
        return None, "snapshot_unverifiable"


def _load_verified_broker_orders() -> tuple[list[dict[str, Any]] | None, str | None]:
    """Re-validate acknowledged Alpaca paper order snapshots. No network."""
    path = os.getenv("OSIRIS_CONTROL_DB", "")
    if not path:
        return [], None
    bodies, reason = _read_control_body(path, "broker-orders", None)
    if reason == "snapshot_missing":
        return None, "snapshot_unverifiable"
    if reason is not None or bodies is None:
        return None, reason or "snapshot_unverifiable"
    from .control_plane.broker import validate_broker_snapshot
    from .control_plane.database import digest

    verified: list[dict[str, Any]] = []
    for raw in bodies:
        try:
            state = _broker_json(raw)
            if not isinstance(state, dict) or state.get("status") != "acknowledged":
                return None, "snapshot_unverifiable"
            order, response = state.get("order"), state.get("response")
            if not isinstance(order, dict) or digest(order) != state.get("fingerprint"):
                return None, "snapshot_unverifiable"
            validate_broker_snapshot(order, response)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return None, "snapshot_unverifiable"
        verified.append({"order": order, "response": response})
    return verified, None


def _normalize_broker_book(
    document: object, now: datetime,
) -> tuple[dict[str, Any] | None, str | None, str | None, str | None]:
    """Return ``(view, digest, as_of, reason)``. A reason means do not compare."""
    if not isinstance(document, dict):
        return None, None, None, "snapshot_unverifiable"
    live = document.get("live_trading_authorized")
    if live is not None and live is not False:
        return None, None, None, "snapshot_unverifiable"
    comparable = {
        key: value for key, value in document.items() if key != "live_trading_authorized"
    }
    if not _string_tree(comparable):
        return None, None, None, "snapshot_unverifiable"
    if any(not isinstance(document.get(field), list) for field in (
        "positions", "fills", "open_orders",
    )):
        return None, None, None, "snapshot_unverifiable"
    if document.get("schema") != BROKER_BOOK_SCHEMA or document.get("mode") != "paper":
        return None, None, None, "snapshot_unverifiable"
    claimed = document.get("digest")
    try:
        actual = broker_book_digest(document)
    except (TypeError, ValueError):
        return None, None, None, "snapshot_unverifiable"
    if not isinstance(claimed, str) or claimed != actual:
        return None, None, None, "snapshot_unverifiable"
    as_of_text = document.get("as_of")
    as_of = _parse_time(as_of_text)
    if as_of is None or not isinstance(as_of_text, str):
        return None, actual, None, "snapshot_unverifiable"
    age = now - as_of
    if age > timedelta(seconds=int(BROKER_SNAPSHOT_MAX_AGE_SECONDS)) or (
        age < -timedelta(seconds=int(BROKER_SNAPSHOT_MAX_FUTURE_SKEW_SECONDS))
    ):
        return None, actual, as_of_text, "snapshot_stale"
    try:
        cash = _signed_money(document.get("cash"))
        buying_power = _signed_money(document.get("buying_power"))
        positions: dict[str, Decimal] = {}
        seen_positions: set[str] = set()
        for row in document["positions"]:
            if not isinstance(row, dict):
                raise ValueError("snapshot_unverifiable")
            symbol = _normalize_symbol(row.get("symbol"))
            quantity = _signed_money(row.get("quantity"))
            if symbol in seen_positions:
                raise ValueError("snapshot_unverifiable")
            seen_positions.add(symbol)
            if quantity != 0:
                positions[symbol] = quantity
        fills = []
        seen_fills: set[str] = set()
        for row in document["fills"]:
            if not isinstance(row, dict):
                raise ValueError("snapshot_unverifiable")
            execution_id = _text_id(row.get("execution_id"), "snapshot_unverifiable")
            if execution_id in seen_fills:
                raise ValueError("snapshot_unverifiable")
            seen_fills.add(execution_id)
            fills.append({
                "execution_id": execution_id,
                "client_order_id": _text_id(row.get("client_order_id"), "snapshot_unverifiable"),
                "symbol": _normalize_symbol(row.get("symbol")),
                "side": _parse_side(row.get("side")),
                "quantity": _money_string(row.get("quantity"), positive=True),
                "price": _money_string(row.get("price"), positive=True),
            })
        open_orders = []
        seen_orders: set[str] = set()
        for row in document["open_orders"]:
            if not isinstance(row, dict):
                raise ValueError("snapshot_unverifiable")
            client_order_id = _text_id(row.get("client_order_id"), "snapshot_unverifiable")
            if client_order_id in seen_orders:
                raise ValueError("snapshot_unverifiable")
            seen_orders.add(client_order_id)
            quantity = _money_string(row.get("quantity"), positive=True)
            filled = _money_string(row.get("filled_quantity"), positive=False)
            leaves = _money_string(row.get("leaves_quantity"), positive=False)
            if Fraction(filled) + Fraction(leaves) != Fraction(quantity):
                raise ValueError("snapshot_unverifiable")
            open_orders.append({
                "client_order_id": client_order_id,
                "symbol": _normalize_symbol(row.get("symbol")),
                "side": _parse_side(row.get("side")),
                "quantity": quantity,
                "filled_quantity": filled,
                "leaves_quantity": leaves,
            })
    except (KeyError, TypeError, ValueError):
        return None, actual, as_of_text, "snapshot_unverifiable"
    return (
        {"cash": cash, "buying_power": buying_power, "positions": positions,
         "fills": fills, "open_orders": open_orders},
        actual, as_of_text, None,
    )


def _ledger_broker_view(conn: sqlite3.Connection) -> dict[str, Any]:
    account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
    reserved_cash, _shares = _reserved(conn)
    cash = Decimal(account["cash"])
    fills = []
    for row in conn.execute("SELECT * FROM paper_exec_fills ORDER BY seq"):
        fills.append({
            "execution_id": row["client_fill_id"],
            "client_order_id": row["client_order_id"],
            "symbol": row["symbol"],
            "side": row["side"],
            "quantity": Decimal(row["quantity"]),
            "price": Decimal(row["price"]),
        })
    open_orders = []
    for row in conn.execute(
        """SELECT * FROM paper_exec_orders
           WHERE state IN ('accepted', 'partially_filled')
           ORDER BY client_order_id"""
    ):
        open_orders.append({
            "client_order_id": row["client_order_id"],
            "symbol": row["symbol"],
            "side": row["side"],
            "quantity": Decimal(row["quantity"]),
            "filled_quantity": Decimal(row["filled_quantity"]),
            "leaves_quantity": Decimal(row["leaves_quantity"]),
        })
    from .control_plane.broker import TERMINAL_BROKER_STATES
    from .paper_broker_reservations import rows as reservation_rows
    for reservation in reservation_rows(conn):
        order, response = reservation["order"], reservation["response"]
        if response is not None and response["status"] in TERMINAL_BROKER_STATES:
            continue
        # Reservations are commitments, not evidence of executed fills. A
        # broker-filled quantity remains an explicit accounting mismatch.
        open_orders.append({
            "client_order_id": reservation["client_order_id"],
            "symbol": order["symbol"].upper(), "side": order["side"].upper(),
            "quantity": Decimal(order["quantity"]),
            "filled_quantity": Decimal(0),
            "leaves_quantity": Decimal(order["quantity"]),
        })
    open_orders.sort(key=lambda order: order["client_order_id"])
    return {
        "cash": cash,
        "reserved_cash": reserved_cash,
        "buying_power": _finite_decimal(Fraction(cash) - Fraction(reserved_cash)),
        "positions": {
            row["symbol"]: Decimal(row["quantity"])
            for row in conn.execute("SELECT symbol, quantity FROM paper_exec_positions")
        },
        "fills": fills,
        "open_orders": open_orders,
    }


def _ledger_fingerprint(conn: sqlite3.Connection) -> str:
    view = _ledger_broker_view(conn)
    material = {
        "buying_power": _canonical(view["buying_power"]),
        "cash": _canonical(view["cash"]),
        "fills": [
            {
                "client_order_id": fill["client_order_id"],
                "execution_id": fill["execution_id"],
                "price": _canonical(fill["price"]),
                "quantity": _canonical(fill["quantity"]),
                "side": fill["side"],
                "symbol": fill["symbol"],
            }
            for fill in view["fills"]
        ],
        "open_orders": [
            {
                "client_order_id": order["client_order_id"],
                "filled_quantity": _canonical(order["filled_quantity"]),
                "leaves_quantity": _canonical(order["leaves_quantity"]),
                "quantity": _canonical(order["quantity"]),
                "side": order["side"],
                "symbol": order["symbol"],
            }
            for order in view["open_orders"]
        ],
        "positions": [
            {"quantity": _canonical(qty), "symbol": symbol}
            for symbol, qty in sorted(view["positions"].items())
        ],
        "reserved_cash": _canonical(view["reserved_cash"]),
    }
    return hashlib.sha256(_canon_json(material).encode()).hexdigest()


def _book_matches_verified_orders(book: dict[str, Any], orders: list[dict[str, Any]]) -> bool:
    from .control_plane.broker import TERMINAL_BROKER_STATES, money

    open_by_id = {row["client_order_id"]: row for row in book["open_orders"]}
    fills_by_order: dict[str, list[dict[str, Any]]] = {}
    for fill in book["fills"]:
        fills_by_order.setdefault(fill["client_order_id"], []).append(fill)
    try:
        for item in orders:
            order, response = item["order"], item["response"]
            client_id = order["client_order_id"]
            filled = money(response.get("filled_qty"), positive=False)
            quantity = money(response.get("qty"))
            recorded = open_by_id.get(client_id)
            is_open = response.get("status") not in TERMINAL_BROKER_STATES
            if is_open:
                if recorded is None:
                    return False
                leaves = _finite_decimal(Fraction(quantity) - Fraction(filled))
                if (
                    recorded["symbol"] != _normalize_symbol(order.get("symbol"))
                    or recorded["side"] != _parse_side(order.get("side"))
                    or recorded["quantity"] != quantity
                    or recorded["filled_quantity"] != filled
                    or recorded["leaves_quantity"] != leaves
                ):
                    return False
            elif recorded is not None:
                return False
            fills = fills_by_order.get(client_id, [])
            total = sum((Fraction(fill["quantity"]) for fill in fills), Fraction(0))
            if total != Fraction(filled):
                return False
            if filled == 0:
                continue
            notional = sum(
                (Fraction(fill["quantity"]) * Fraction(fill["price"]) for fill in fills),
                Fraction(0),
            )
            if notional / total != Fraction(money(response.get("filled_avg_price"))):
                return False
            for fill in fills:
                if fill["symbol"] != _normalize_symbol(order.get("symbol")) or (
                    fill["side"] != _parse_side(order.get("side"))
                ):
                    return False
    except (ValueError, TypeError, KeyError, ZeroDivisionError, ArithmeticError):
        return False
    return True


def _classify_broker_breaks(ledger: dict[str, Any], book: dict[str, Any]) -> list[dict[str, str]]:
    breaks: list[dict[str, str]] = []
    if _exceeds(ledger["cash"], book["cash"], BROKER_CASH_TOLERANCE):
        breaks.append({
            "code": "cash",
            "ledger": _canonical(ledger["cash"]),
            "broker": _canonical(book["cash"]),
            "tolerance": _canonical(BROKER_CASH_TOLERANCE),
        })
    if _exceeds(ledger["buying_power"], book["buying_power"], BROKER_BUYING_POWER_TOLERANCE):
        breaks.append({
            "code": "reservation_buying_power",
            "ledger": _canonical(ledger["buying_power"]),
            "broker": _canonical(book["buying_power"]),
            "reserved_cash": _canonical(ledger["reserved_cash"]),
            "tolerance": _canonical(BROKER_BUYING_POWER_TOLERANCE),
        })
    symbols = set(ledger["positions"]) | set(book["positions"])
    for symbol in sorted(symbols):
        left = ledger["positions"].get(symbol, Decimal("0"))
        right = book["positions"].get(symbol, Decimal("0"))
        if _exceeds(left, right, BROKER_QUANTITY_TOLERANCE):
            breaks.append({
                "code": "position_quantity",
                "symbol": symbol,
                "ledger": _canonical(left),
                "broker": _canonical(right),
                "tolerance": _canonical(BROKER_QUANTITY_TOLERANCE),
            })
    ledger_fills = {fill["execution_id"]: fill for fill in ledger["fills"]}
    book_fills = {fill["execution_id"]: fill for fill in book["fills"]}
    for execution_id in sorted(set(ledger_fills) - set(book_fills)):
        breaks.append({"code": "missing_fill", "execution_id": execution_id})
    for execution_id in sorted(set(book_fills) - set(ledger_fills)):
        breaks.append({"code": "extra_fill", "execution_id": execution_id})
    for execution_id in sorted(set(ledger_fills) & set(book_fills)):
        left, right = ledger_fills[execution_id], book_fills[execution_id]
        if _exceeds(left["quantity"], right["quantity"], BROKER_QUANTITY_TOLERANCE):
            breaks.append({
                "code": "fill_quantity",
                "execution_id": execution_id,
                "ledger": _canonical(left["quantity"]),
                "broker": _canonical(right["quantity"]),
            })
        if _exceeds(left["price"], right["price"], BROKER_QUANTITY_TOLERANCE):
            breaks.append({
                "code": "fill_price",
                "execution_id": execution_id,
                "ledger": _canonical(left["price"]),
                "broker": _canonical(right["price"]),
            })
        if (
            left["symbol"] != right["symbol"]
            or left["side"] != right["side"]
            or left["client_order_id"] != right["client_order_id"]
        ):
            breaks.append({"code": "fill_mismatch", "execution_id": execution_id})
    ledger_orders = {order["client_order_id"]: order for order in ledger["open_orders"]}
    book_orders = {order["client_order_id"]: order for order in book["open_orders"]}
    for client_order_id in sorted(set(ledger_orders) - set(book_orders)):
        breaks.append({"code": "orphan_open_order_ledger", "client_order_id": client_order_id})
    for client_order_id in sorted(set(book_orders) - set(ledger_orders)):
        breaks.append({"code": "orphan_open_order_broker", "client_order_id": client_order_id})
    for client_order_id in sorted(set(ledger_orders) & set(book_orders)):
        left, right = ledger_orders[client_order_id], book_orders[client_order_id]
        if left["symbol"] != right["symbol"] or left["side"] != right["side"]:
            breaks.append({"code": "open_order_mismatch", "client_order_id": client_order_id})
        elif any(
            _exceeds(left[field], right[field], BROKER_QUANTITY_TOLERANCE)
            for field in ("quantity", "filled_quantity", "leaves_quantity")
        ):
            breaks.append({
                "code": "open_order_quantity",
                "client_order_id": client_order_id,
                "ledger": _canonical(left["leaves_quantity"]),
                "broker": _canonical(right["leaves_quantity"]),
            })
    breaks.sort(key=lambda item: (
        item["code"], item.get("symbol", ""), item.get("execution_id", ""),
        item.get("client_order_id", ""),
    ))
    return breaks


def _broker_gate_breaks(conn: sqlite3.Connection) -> list[str]:
    """Block new orders while the latest broker run is not clean.

    No recorded run leaves the paper book on its existing self-check. A later
    clean run is the only way to clear this break.
    """
    row = conn.execute(
        """SELECT payload FROM paper_exec_audit
           WHERE event='broker_reconciliation' ORDER BY seq DESC LIMIT 1"""
    ).fetchone()
    if row is None:
        return []
    try:
        payload = json.loads(row["payload"])
    except json.JSONDecodeError:
        return ["broker_reconciliation"]
    if not isinstance(payload, dict) or payload.get("status") != "clean":
        return ["broker_reconciliation"]
    return []


def _broker_public(
    *, status: str, reason: str | None, breaks: list[dict[str, str]],
    snapshot_digest: str | None, snapshot_as_of: str | None,
    ledger_fingerprint: str | None, persisted: bool, audit_seq: int | None,
) -> dict[str, Any]:
    return {
        "status": status,
        "reason": reason,
        "breaks": breaks,
        "tolerances": _broker_tolerances(),
        "snapshot_digest": snapshot_digest,
        "snapshot_as_of": snapshot_as_of,
        "ledger_fingerprint": ledger_fingerprint,
        "persisted": persisted,
        "audit_seq": audit_seq,
        "new_risk_allowed": status == "clean",
        "live_execution": False,
        "broker_order_submitted": False,
        "live_trading_authorized": False,
        "mode": "paper_only",
    }


def _persist_broker_run(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[bool, int]:
    encoded = _canon_json(payload)
    last = conn.execute(
        """SELECT seq, payload FROM paper_exec_audit
           WHERE event='broker_reconciliation' ORDER BY seq DESC LIMIT 1"""
    ).fetchone()
    if last is not None and last["payload"] == encoded:
        # Replay of the identical run: fence-check only, write nothing.
        assert_paper_authority(conn)
        return False, int(last["seq"])
    hold_paper_authority(conn)
    seq, _digest = _append_audit(conn, "broker_reconciliation", None, payload)
    return True, seq


def _decision_clock(now: object) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("invalid_clock")
        return now.astimezone(timezone.utc)
    parsed = _parse_time(now)
    if parsed is None:
        raise ValueError("invalid_clock")
    return parsed


def reconcile_broker_book(*, now: object = None) -> dict[str, Any]:
    """Compare the durable paper book to an independent paper-broker snapshot.

    The snapshot is a recorded fixture (``OSIRIS_PAPER_BROKER_SNAPSHOT``) or the
    control-plane ``broker-book`` / ``account`` document. Verified
    ``broker-orders`` snapshots are re-checked when that database is configured.
    Caller-supplied positions, cash, and fills are not read. A missing, stale,
    or unverifiable snapshot is ``unreconciled`` and is never ``clean``.
    """
    clock = _decision_clock(now)
    document, load_reason = _load_broker_document()
    verified: list[dict[str, Any]] | None = []
    verified_reason = None
    if load_reason is None:
        verified, verified_reason = _load_verified_broker_orders()
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Persisting a reconciliation run is a ledger mutation, fenced
            # in _persist_broker_run; the early unreconciled returns below
            # write nothing and need no lease.
            account = conn.execute("SELECT 1 FROM paper_exec_meta WHERE id=1").fetchone()
            if account is None:
                conn.rollback()
                return _broker_public(
                    status="unreconciled", reason="account_not_initialized", breaks=[],
                    snapshot_digest=None, snapshot_as_of=None, ledger_fingerprint=None,
                    persisted=False, audit_seq=None,
                )
            try:
                _verify_audit(conn)
            except ValueError:
                conn.rollback()
                return _broker_public(
                    status="unreconciled", reason="audit_chain_corrupt", breaks=[],
                    snapshot_digest=None, snapshot_as_of=None, ledger_fingerprint=None,
                    persisted=False, audit_seq=None,
                )
            fingerprint = _ledger_fingerprint(conn)
            internal = [
                item for item in _reconcile_breaks(conn) if item != "broker_reconciliation"
            ]
            status = "unreconciled"
            reason = load_reason
            classified: list[dict[str, str]] = []
            digest = None
            as_of = None
            if load_reason is None and verified_reason is not None:
                reason = verified_reason
            elif load_reason is None and verified is not None:
                view, digest, as_of, normalize_reason = _normalize_broker_book(document, clock)
                if normalize_reason is not None:
                    reason = normalize_reason
                elif not _book_matches_verified_orders(view, verified):
                    reason = "snapshot_unverifiable"
                else:
                    classified = _classify_broker_breaks(_ledger_broker_view(conn), view)
                    if internal:
                        status = "unreconciled"
                        reason = "ledger_reconciliation_break"
                    elif classified:
                        status = "breaks"
                        reason = None
                    else:
                        status = "clean"
                        reason = None
            payload = {
                "schema": BROKER_RECONCILIATION_SCHEMA,
                "status": status,
                "reason": reason,
                "breaks": classified,
                "tolerances": _broker_tolerances(),
                "snapshot_digest": digest,
                "snapshot_as_of": as_of,
                "ledger_fingerprint": fingerprint,
                "live_execution": False,
                "broker_order_submitted": False,
                "live_trading_authorized": False,
            }
            persisted, seq = _persist_broker_run(conn, payload)
            _commit(conn)
            return _broker_public(
                status=status, reason=reason, breaks=classified, snapshot_digest=digest,
                snapshot_as_of=as_of, ledger_fingerprint=fingerprint, persisted=persisted,
                audit_seq=seq,
            )
        except Exception:
            _rollback(conn)
            raise
        finally:
            conn.close()


def broker_reconciliation_history() -> list[dict[str, Any]]:
    """Replay persisted broker-reconciliation runs from the paper audit chain."""
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN")
            account = conn.execute("SELECT 1 FROM paper_exec_meta WHERE id=1").fetchone()
            if account is None:
                return []
            _verify_audit(conn)
            rows = conn.execute(
                """SELECT seq, payload, row_hash FROM paper_exec_audit
                   WHERE event='broker_reconciliation' ORDER BY seq"""
            ).fetchall()
            return [
                {"seq": int(row["seq"]), "row_hash": row["row_hash"],
                 "payload": json.loads(row["payload"])}
                for row in rows
            ]
        finally:
            conn.rollback()
            conn.close()


def reject_caller_supplied_book(body: object) -> dict[str, Any] | None:
    """Reject any reconcile body that tries to supply the books being compared.

    ``now`` is a decision clock, not a position or a cash balance.
    """
    if not isinstance(body, dict) or any(key != "now" for key in body):
        fields = sorted(body) if isinstance(body, dict) else []
        return {
            "status": "unreconciled",
            "reason": "caller_supplied_numbers_rejected",
            "rejected_fields": fields,
            "breaks": [],
            "position_differences": {},
            "position_breaks": {},
            "cash_difference": None,
            "filled_quantity_by_order": {},
            "new_risk_allowed": False,
            "live_execution": False,
            "broker_order_submitted": False,
            "live_trading_authorized": False,
            "mode": "paper_only",
        }
    return None


def reconciliation_report(*, record_mismatch: bool = False) -> dict[str, Any]:
    """Expected-versus-recorded cash, positions, and P&L. Mismatches can be audited."""
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
            if account is None:
                _rollback(conn)
                return {
                    "initialized": False, "passed": False, "breaks": ["account_not_initialized"],
                    "mismatches": [{
                        "field": "account", "expected": "initialized", "recorded": None,
                    }],
                    "fields": [], "positions": [], "warnings": [], "open_orders": [],
                    "daily_loss_basis": DAILY_LOSS_BASIS,
                    "live_execution": False, "broker_order_submitted": False, "mode": "paper_only",
                }
            try:
                _verify_audit(conn)
            except ValueError:
                _rollback(conn)
                return {
                    "initialized": True, "passed": False, "breaks": ["audit_chain_corrupt"],
                    "mismatches": [{
                        "field": "audit", "expected": "intact", "recorded": "corrupt",
                    }],
                    "fields": [], "positions": [], "warnings": [], "open_orders": [],
                    "daily_loss_basis": DAILY_LOSS_BASIS,
                    "live_execution": False, "broker_order_submitted": False, "mode": "paper_only",
                }
            report = _build_reconciliation_report(conn, account)
            if record_mismatch and report["breaks"]:
                payload = {
                    "breaks": report["breaks"],
                    "live_execution": False,
                    "broker_order_submitted": False,
                }
                encoded = _canon_json(payload)
                last = conn.execute(
                    "SELECT event, payload FROM paper_exec_audit ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                if (
                    last is None
                    or last["event"] != "reconciliation_mismatch"
                    or last["payload"] != encoded
                ):
                    hold_paper_authority(conn)
                    _append_audit(conn, "reconciliation_mismatch", None, payload)
                _commit(conn)
            else:
                _rollback(conn)
            return report
        except Exception:
            _rollback(conn)
            raise
        finally:
            conn.close()


def _snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
    if account is None:
        return {
            "initialized": False, "mode": "paper_only", "live_execution": False,
            "broker_order_submitted": False, "fill_count": 0, "positions": [],
            "audit": [],
            "authority": authority_view(conn),
            "corporate_actions": corporate_action_view(conn),
        }
    positions = [
        {"symbol": row["symbol"], "quantity": row["quantity"], "average_cost": row["average_cost"]}
        for row in conn.execute("SELECT * FROM paper_exec_positions ORDER BY symbol")
    ]
    audit = [dict(row) for row in conn.execute(
        "SELECT seq, client_order_id, event, payload, prev_hash, row_hash "
        "FROM paper_exec_audit ORDER BY seq"
    )]
    from .paper_broker_execution_store import public as public_execution_evidence
    from .paper_broker_reservations import accounting_pending
    from .paper_broker_reservations import public as public_reservations
    reserved_cash, reserved_sells = _reserved(conn)
    return {
        "initialized": True, "mode": "paper_only", "live_execution": False,
        "broker_order_submitted": False,
        "cash": account["cash"], "initial_cash": account["initial_cash"],
        "realized_pnl": account["realized_pnl"],
        "unrealized_pnl": account["unrealized_pnl"],
        "kill_switch_active": bool(account["kill_switch"]),
        "fill_count": conn.execute("SELECT COUNT(*) FROM paper_exec_fills").fetchone()[0],
        "order_count": conn.execute("SELECT COUNT(*) FROM paper_exec_orders").fetchone()[0],
        "positions": positions,
        "broker_reservations": public_reservations(conn),
        "broker_execution_evidence": public_execution_evidence(conn),
        "broker_accounting_pending": accounting_pending(conn),
        "reserved_cash": _canonical(reserved_cash),
        "available_cash": _canonical(_finite_decimal(Fraction(account["cash"]) - Fraction(reserved_cash))),
        "reserved_sell_quantities": {key: _canonical(value) for key, value in reserved_sells.items()},
        "marks": [dict(row) for row in conn.execute(
            "SELECT symbol, price, observed_at FROM paper_exec_marks ORDER BY symbol"
        )],
        "market_data_quality": _market_data_quality(conn),
        "recent_fills": [
            {**dict(row), "created_at": None}
            for row in conn.execute(
                """SELECT symbol, side, quantity, price, fee, realized_pnl
                   FROM paper_exec_fills ORDER BY seq DESC LIMIT 20"""
            )
        ],
        "orders": [
            {
                "client_order_id": row["client_order_id"], "state": row["state"],
                "status": row["status"], "symbol": row["symbol"], "side": row["side"],
                "quantity": row["quantity"], "filled_quantity": row["filled_quantity"],
                "leaves_quantity": row["leaves_quantity"],
                "time_in_force": _column(row, "time_in_force", "day"),
                "expires_at": _column(row, "expires_at", ""),
            }
            for row in conn.execute("SELECT * FROM paper_exec_orders ORDER BY client_order_id")
        ],
        "open_orders": [
            {
                "client_order_id": row["client_order_id"],
                "symbol": row["symbol"], "side": row["side"], "state": row["state"],
                "quantity": row["quantity"], "filled_quantity": row["filled_quantity"],
                "leaves_quantity": row["leaves_quantity"], "price": row["price"],
                "time_in_force": _column(row, "time_in_force", "day"),
                "expires_at": _column(row, "expires_at", ""),
            }
            for row in conn.execute(
                """SELECT * FROM paper_exec_orders
                   WHERE state IN ('accepted', 'partially_filled')
                   ORDER BY client_order_id"""
            )
        ],
        "audit": audit,
        "authority": authority_view(conn),
        "corporate_actions": corporate_action_view(conn),
    }


_QUALITY_REASONS = frozenset({
    "source_unauthenticated", "source_unentitled", "missing_instrument_or_source",
    "invalid_price", "invalid_timestamp", "invalid_previous_timestamp",
    "event_after_receipt", "future_receipt", "out_of_order_observation",
    "stale_observation", "crossed_quote", "locked_quote", "outlier_price",
    "duplicate_tick", "duplicate_or_out_of_order", "sequence_gap",
    "invalid_sequence", "invalid_jump_threshold", "feed_tick_rejected",
})


def _count_quality(counts: dict[str, dict[str, int]], symbol: object, reason: object) -> None:
    if not isinstance(symbol, str) or not isinstance(reason, str):
        return
    bucket = counts.setdefault(symbol, {})
    bucket[reason] = bucket.get(reason, 0) + 1


def _market_data_quality(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Per-symbol gate counts and the last good mark. Read-only."""
    counts: dict[str, dict[str, int]] = {}
    for row in conn.execute("SELECT event, payload FROM paper_exec_audit ORDER BY seq"):
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if row["event"] == "market_observation_rejected":
            _count_quality(counts, payload.get("symbol"), payload.get("reason"))
        elif row["event"] == "mark_to_market" and isinstance(payload.get("marks"), dict):
            for symbol in payload["marks"]:
                _count_quality(counts, symbol, "accepted")
        elif row["event"] == "order_decided" and payload.get("reason") in _QUALITY_REASONS:
            _count_quality(counts, payload.get("symbol"), payload.get("reason"))
    marks = {
        row["symbol"]: row for row in conn.execute(
            "SELECT symbol, price, observed_at FROM paper_exec_marks"
        )
    }
    try:
        cursors = {
            row["symbol"]: row for row in conn.execute(
                "SELECT symbol, source, sequence, gap_open FROM paper_exec_mark_quality"
            )
        }
    except sqlite3.OperationalError:
        cursors = {}
    view = []
    for symbol in sorted(set(marks) | set(counts) | set(cursors)):
        mark = marks.get(symbol)
        cursor = cursors.get(symbol)
        view.append({
            "symbol": symbol,
            "last_good_at": None if mark is None else mark["observed_at"],
            "last_price": None if mark is None else mark["price"],
            "counts": counts.get(symbol, {}),
            "sequence": None if cursor is None or cursor["sequence"] is None else int(cursor["sequence"]),
            "gap_open": bool(cursor["gap_open"]) if cursor is not None else False,
            "source": None if cursor is None else cursor["source"],
            "live_trading_authorized": False,
        })
    return view


def market_data_quality() -> dict[str, Any]:
    """Read-only per-symbol data-quality status. Does not admit a price."""
    blank = {
        "initialized": False, "symbols": [], "live_trading_authorized": False,
        "live_execution": False, "broker_order_submitted": False, "mode": "paper_only",
    }
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN")
            if conn.execute("SELECT 1 FROM paper_exec_meta WHERE id=1").fetchone() is None:
                return blank
            blank["initialized"] = True
            blank["symbols"] = _market_data_quality(conn)
            return blank
        finally:
            conn.rollback()
            conn.close()


def snapshot() -> dict[str, Any]:
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN")
            return _snapshot(conn)
        finally:
            conn.close()


def _order_decision_payload(conn: sqlite3.Connection, order: sqlite3.Row) -> dict[str, Any]:
    row = conn.execute(
        "SELECT payload FROM paper_exec_audit WHERE row_hash=? AND event='order_decided' "
        "AND client_order_id=?", (order["risk_decision_id"], order["client_order_id"]),
    ).fetchone()
    if row is None:
        return {}
    payload = json.loads(row[0])
    return payload if isinstance(payload, dict) else {}


def _order_origin_reference(conn: sqlite3.Connection, order: sqlite3.Row) -> str | None:
    value = _order_decision_payload(conn, order).get("origin_reference")
    return value if isinstance(value, str) else None


def _order_strategy(conn: sqlite3.Connection, order: sqlite3.Row) -> str | None:
    value = _order_decision_payload(conn, order).get("strategy_id")
    return value if isinstance(value, str) else None


def _order_reference_price(conn: sqlite3.Connection, order: sqlite3.Row) -> str | None:
    """Arrival/reference price journaled on the decision, if the server set one."""
    value = _order_decision_payload(conn, order).get("reference_price")
    return value if isinstance(value, str) else None


def _strategy_id(value: Any) -> str | None:
    if value is None:
        return None
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or any(ch not in alphabet for ch in value):
        raise ValueError("invalid_strategy_id")
    return value


def get_paper_order(client_order_id: Any) -> dict[str, Any] | None:
    """Recover a durable order outcome without deciding or submitting it again."""
    key = _text_id(client_order_id, "invalid_client_order_id")
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN")
            _assert_ready(conn)
            order = conn.execute(
                "SELECT * FROM paper_exec_orders WHERE client_order_id=?", (key,)
            ).fetchone()
            if order is None:
                return None
            result = _public(order, _latest_fill(conn, key), replay=False)
            result.update({
                name: order[name] for name in (
                    "symbol", "side", "quantity", "price", "fee", "created_at",
                )
            })
            origin = _order_origin_reference(conn, order)
            if origin is not None:
                result["origin_reference"] = origin
            strategy = _order_strategy(conn, order)
            if strategy is not None:
                result["strategy_id"] = strategy
            reference = _order_reference_price(conn, order)
            if reference is not None:
                result["reference_price"] = reference
            return result
        finally:
            conn.close()


def execution_status(*, read_only: bool = False) -> dict[str, Any]:
    """Account and reconciliation from one SQLite snapshot, including across processes."""
    with _lock:
        if read_only:
            assert_ledgers_distinct()
            path = os.getenv("OSIRIS_PAPER_EXECUTION_DB", "")
            if not path or path == ":memory:" or not Path(path).is_file():
                return {
                    "account": {"initialized": False, "mode": "paper_only", "positions": [],
                                "fill_count": 0, "live_execution": False,
                                "broker_order_submitted": False},
                    "reconciliation": {"initialized": False, "passed": False,
                                       "breaks": ["account_not_initialized"]},
                }
            conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True,
                                   timeout=15, isolation_level=None)
            conn.row_factory = sqlite3.Row
        else:
            conn = _connect()
        try:
            conn.execute("BEGIN")
            account = conn.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
            error = None
            if account is None:
                error = "account_not_initialized"
            else:
                try:
                    _verify_audit(conn)
                except ValueError:
                    error = "audit_chain_corrupt"
            report = (
                {
                    "initialized": account is not None,
                    "passed": False, "breaks": [error],
                    "fields": [], "positions": [], "warnings": [], "open_orders": [],
                    "mismatches": [], "daily_loss_basis": DAILY_LOSS_BASIS,
                    "live_execution": False, "broker_order_submitted": False,
                    "mode": "paper_only",
                }
                if error is not None else _build_reconciliation_report(conn, account)
            )
            return {"account": _snapshot(conn), "reconciliation": report}
        finally:
            conn.close()


def daily_loss_gate(*, now: object = None) -> dict[str, Any]:
    """Read-only paper daily-loss gate. Does not create or write the ledger.

    Reconciliation, policy and fresh marks come from one read-only transaction.
    Match execution's adverse-unrealized policy; unknown losses never look clear.
    """
    blank = {
        "basis": DAILY_LOSS_BASIS,
        "state": "unavailable",
        "reason": "account_unavailable",
        "realized_pnl": None,
        "unrealized_pnl": None,
        "adverse_daily_pnl": None,
        "limit": None,
        "live_execution": False,
    }
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB", "")
    if not path or path == ":memory:":
        blank["reason"] = "not_configured"
        return blank
    try:
        assert_ledgers_distinct()
    except ValueError:
        return blank
    if not Path(path).is_file():
        blank["reason"] = "not_initialized"
        return blank
    now = datetime.now(timezone.utc).isoformat() if now is None else now
    if _parse_time(now) is None:
        return blank
    connection = None
    try:
        connection = sqlite3.connect(
            Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15, isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        account = connection.execute("SELECT * FROM paper_exec_meta WHERE id=1").fetchone()
        if account is None:
            blank["reason"] = "not_initialized"
            return blank
        _verify_audit(connection)
        from .paper_broker_reservations import accounting_pending, configured_inventory_reason
        if accounting_pending(connection):
            blank["reason"] = "broker_fills_require_accounting"
            return blank
        inventory_reason = configured_inventory_reason(connection)
        if inventory_reason is not None:
            blank["reason"] = inventory_reason
            return blank
        if _reconcile_breaks(connection):
            blank["reason"] = "reconciliation_unavailable"
            return blank
        realized, limit = Decimal(account["realized_pnl"]), Decimal(account["max_daily_loss"])
        unrealized, unmarked = _expected_unrealized(
            _open_positions(connection), _fresh_mark_prices(connection, account, now),
            exact=_closing_settlement_enabled(connection),
        )
        if unmarked and realized > -limit:
            blank["reason"] = "unrealized_pnl_unavailable"
            return blank
        adverse = _finite_decimal(Fraction(realized) + (min(Fraction(unrealized), Fraction(0)) if not unmarked else Fraction(0)))
        return {
            "basis": DAILY_LOSS_BASIS,
            "state": "limit_reached" if adverse <= -limit else "clear",
            "reason": None, "realized_pnl": _canonical(realized),
            "unrealized_pnl": None if unmarked else _canonical(unrealized),
            "adverse_daily_pnl": _canonical(adverse), "limit": _canonical(limit),
            "live_execution": False,
        }
    except (ValueError, ArithmeticError, sqlite3.Error, OSError):
        blank["reason"] = "reconciliation_unavailable"
        return blank
    finally:
        if connection is not None:
            connection.close()


_RISK_LIMIT_FIELDS = (
    "max_order_notional", "max_position_notional", "max_daily_loss", "max_gross_exposure",
)


def read_risk_limits() -> dict[str, Any]:
    """Read-only paper risk limits. Does not create or write the ledger.

    Amounts are returned only when reconciliation passed, the account is
    paper-only, and the stored kill switch still matches that snapshot.
    """
    blank = {
        "status": "unavailable",
        "reason": "account_unavailable",
        "limits": None,
        "kill_switch_active": None,
        "live_execution": False,
        "broker_order_submitted": False,
    }
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB", "")
    if not path or path == ":memory:":
        blank["reason"] = "not_configured"
        return blank
    if not Path(path).is_file():
        blank["reason"] = "not_initialized"
        return blank
    try:
        current = execution_status(read_only=True)
    except (ValueError, ArithmeticError, sqlite3.Error, OSError):
        return blank
    account = current.get("account") if isinstance(current, dict) else None
    report = current.get("reconciliation") if isinstance(current, dict) else None
    if not isinstance(account, dict) or not isinstance(report, dict):
        return blank
    if (
        account.get("live_execution") is not False
        or account.get("broker_order_submitted") is not False
        or account.get("mode") != "paper_only"
    ):
        return blank
    if account.get("initialized") is not True:
        blank["reason"] = "not_initialized"
        return blank
    if account.get("broker_accounting_pending") is True:
        blank["reason"] = "broker_fills_require_accounting"
        return blank
    if report.get("passed") is not True:
        blank["reason"] = "reconciliation_unavailable"
        return blank
    if type(account.get("kill_switch_active")) is not bool:
        return blank
    connection = None
    try:
        connection = sqlite3.connect(
            Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15,
        )
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """SELECT kill_switch, max_order_notional, max_position_notional,
                      max_daily_loss, max_gross_exposure
               FROM paper_exec_meta WHERE id=1"""
        ).fetchone()
    except (sqlite3.Error, OSError):
        return blank
    finally:
        if connection is not None:
            connection.close()
    if row is None:
        blank["reason"] = "not_initialized"
        return blank
    kill = row["kill_switch"]
    if kill not in (0, 1) or bool(kill) is not account["kill_switch_active"]:
        return blank
    limits: dict[str, str] = {}
    try:
        for name in _RISK_LIMIT_FIELDS:
            value = Decimal(row[name])
            if not value.is_finite():
                return blank
            if name == "max_daily_loss":
                if value < 0:
                    return blank
            elif value <= 0:
                return blank
            limits[name] = _canonical(value)
    except (InvalidOperation, TypeError, KeyError, ArithmeticError):
        return blank
    return {
        "status": "available",
        "reason": None,
        "limits": limits,
        "kill_switch_active": bool(kill),
        "live_execution": False,
        "broker_order_submitted": False,
    }


def account_valuation(
    account: dict[str, Any], *, now: datetime | None = None,
    max_age_seconds: float = 300, max_future_skew_seconds: float = 60,
) -> dict[str, Any]:
    """One valuation policy for every read-only view of the canonical account.

    Canonical cash and realized P&L remain known without marks. Equity, market
    value and unrealized P&L require a fresh mark for every accounted holding.
    Unaccounted broker fills make those totals unknown even with fresh marks;
    external P&L is not inferred from the canonical realized figure. Callers
    must reconcile the account before using this projection.
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("valuation_timezone_required")
    policies = (max_age_seconds, max_future_skew_seconds)
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
           for v in policies) or not 0 < max_age_seconds <= float(MAX_MARKET_AGE_SECONDS) \
            or not 0 <= max_future_skew_seconds <= float(MAX_FUTURE_SKEW_SECONDS):
        raise ValueError("invalid_valuation_policy")
    if account.get("broker_accounting_pending") is True:
        return {
            "market_value": None,
            "pnl": {"realized": account["realized_pnl"], "unrealized": None, "equity": None},
            "valuation_warnings": ["broker_fills_require_accounting"],
            "valuation_as_of": None,
            "marks_available": False,
        }
    marks = {row["symbol"]: row for row in account.get("marks", [])}
    market_value, times, warnings = Decimal("0"), [], []
    for position in account["positions"]:
        quantity = Decimal(position["quantity"])
        if quantity == 0:
            continue
        symbol = position["symbol"]
        if symbol not in marks:
            warnings.append(f"unmarked:{symbol}")
            continue
        marked_at = _parse_time(marks[symbol].get("observed_at"))
        if marked_at is None:
            warnings.append(f"invalid_mark_time:{symbol}")
            continue
        age = (current - marked_at).total_seconds()
        if not -max_future_skew_seconds <= age <= max_age_seconds:
            warnings.append(f"stale_mark:{symbol}")
            continue
        market_value = _finite_decimal(Fraction(market_value) + Fraction(quantity) * Fraction(marks[symbol]["price"]))
        times.append(marked_at)
    complete = not warnings
    return {
        "market_value": _canonical(market_value) if complete else None,
        "pnl": {
            "realized": account["realized_pnl"],
            "unrealized": account["unrealized_pnl"] if complete else None,
            "equity": _canonical(_finite_decimal(Fraction(account["cash"]) + Fraction(market_value))) if complete else None,
        },
        "valuation_warnings": warnings,
        "valuation_as_of": min(times).isoformat() if times and complete else None,
        "marks_available": complete,
    }


def reconcile() -> dict[str, Any]:
    with _lock:
        conn = _connect()
        try:
            conn.execute("BEGIN")
            account = conn.execute("SELECT 1 FROM paper_exec_meta WHERE id=1").fetchone()
            if account is None:
                return {
                    "initialized": False, "passed": False, "breaks": ["account_not_initialized"],
                    "live_execution": False,
                }
            try:
                _verify_audit(conn)
            except ValueError:
                breaks = ["audit_chain_corrupt"]
            else:
                breaks = _reconcile_breaks(conn)
            state = {
                "initialized": True, "passed": not breaks, "breaks": breaks,
                "live_execution": False, "broker_order_submitted": False, "mode": "paper_only",
            }
            return state
        finally:
            conn.close()


def recover() -> dict[str, Any]:
    """Re-open the ledger the way a restarted process would."""
    with _lock:
        conn = _connect()
        try:
            _assert_ready(conn)
            report = {"audit_ok": True, "passed": True, "live_execution": False, "mode": "paper_only"}
        finally:
            conn.close()
    report["snapshot"] = snapshot()
    report["open_orders"] = report["snapshot"].get("open_orders", [])
    return report


def submit_approved_workflow(result: dict[str, Any], **order: Any) -> dict[str, Any]:
    """Forward only a current, controlled paper-intent proposal to the ledger.

    This is a *defense-in-depth* contract check, not authentication of an
    arbitrary dictionary. The durable paper ledger independently rechecks
    risk, freshness and its persisted kill-switch. No live order is routed.
    """
    execution = result.get("execution") if isinstance(result, dict) else None
    risk = result.get("risk") if isinstance(result, dict) else None
    intent = result.get("paper_order_intent") if isinstance(result, dict) else None
    if not isinstance(execution, dict) or execution.get("live_execution") is not False:
        raise ValueError("live_execution_disabled")
    if execution.get("broker_order_submitted") is not False:
        raise ValueError("live_execution_disabled")

    def refused(reason: str) -> dict[str, Any]:
        return {
            "status": "not_submitted", "reason": reason, "fill": None,
            "live_execution": False, "broker_order_submitted": False,
            "mode": "paper_only",
        }

    if (
        not isinstance(risk, dict)
        or risk.get("approved_for_paper") is not True
        or not isinstance(intent, dict)
        or intent.get("status") != "PAPER_INTENT_APPROVED"
    ):
        return refused(
            risk.get("reason", "risk_not_approved")
            if isinstance(risk, dict) else "risk_not_approved"
        )

    # Prior helper versions could approve without kill-switch/freshness
    # evidence. Never forward those legacy or uncontrolled approvals.
    if (
        result.get("workflow") != "research_to_paper_risk_gate"
        or execution.get("mode") != "paper_only"
        or risk.get("limits_evaluated") is not True
        or risk.get("live_execution") is not False
        or risk.get("reason") != "approved_for_simulation_only"
    ):
        return refused("approval_evidence_missing")

    def valid_quantity_or_price(actual: Any, expected: Any) -> bool:
        if isinstance(actual, bool) or isinstance(expected, bool):
            return False
        try:
            a, b = Decimal(str(actual)), Decimal(str(expected))
        except (TypeError, ValueError, InvalidOperation):
            return False
        return a.is_finite() and b.is_finite() and a > 0 and b > 0 and a == b

    expected_symbol = intent.get("symbol")
    expected_side = intent.get("side")
    selected_symbol = order.get("symbol", expected_symbol)
    selected_side = order.get("side", expected_side)
    selected_quantity = order.get("quantity", intent.get("quantity"))
    selected_price = order.get("price", intent.get("reference_price"))
    if (
        not isinstance(expected_symbol, str)
        or not isinstance(expected_side, str)
        or expected_side not in ("BUY", "SELL")
        or not isinstance(selected_symbol, str)
        or not isinstance(selected_side, str)
        or selected_symbol.strip().upper() != expected_symbol
        or selected_side.strip().upper() != expected_side
        or expected_symbol != result.get("symbol")
        or not valid_quantity_or_price(selected_quantity, intent.get("quantity"))
        or not valid_quantity_or_price(selected_price, intent.get("reference_price"))
    ):
        return refused("paper_intent_mismatch")

    raw = {
        "symbol": expected_symbol,
        "side": expected_side,
        "quantity": selected_quantity,
        "price": selected_price,
    }
    raw.update({
        key: value for key, value in order.items()
        if key not in {"symbol", "side", "quantity", "price"}
    })
    for field in ("quantity", "price", "fee"):
        if isinstance(raw.get(field), float):
            if not math.isfinite(raw[field]):
                raise ValueError("invalid_number")
            raw[field] = str(raw[field])
    return submit_paper_order(**raw)

def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/paper/execution/surveillance")
def api_paper_surveillance(actor=Depends(_require_research_read)):
    """Review the paper journal. Query parameters are not events and are ignored."""
    from .paper_surveillance import review_paper_journal
    return review_paper_journal()


@router.get("/paper/execution/asset-exposure")
def api_paper_asset_exposure(as_of: str, actor=Depends(_require_research_read)):
    """Classify paper holdings by master asset class. Correlations are not estimated."""
    from .paper_asset_exposure import paper_asset_exposure
    return _guard(paper_asset_exposure, as_of)


@router.get("/paper/execution/counterparties")
def api_paper_counterparties(as_of: str, actor=Depends(_require_research_read)):
    """Venue exposure from the paper book. Caller exposures are ignored."""
    from .paper_counterparty import paper_counterparty_exposure
    return _guard(paper_counterparty_exposure, as_of)


@router.get("/paper/execution/routes")
def api_paper_routes(actor=Depends(_require_research_read)):
    """Paper execution records. This route does not send an order."""
    from .paper_routes import paper_route_records
    return paper_route_records()


@router.get("/paper/execution/attribution")
def api_paper_attribution(as_of: str, actor=Depends(_require_research_read)):
    """Symbol/strategy P&L, fees, slippage, price movement from the paper book (#395).

    Caller-supplied strategy/slippage/P&L are ignored; only tags and arrival
    references journaled in the canonical ledger are attributed.
    """
    from .paper_attribution import paper_book_attribution
    return _guard(paper_book_attribution, as_of)


@router.post("/paper/execution/stress")
def api_paper_stress(p: dict = Body(...)):
    """Shock canonical marks. The body cannot replace positions or prices."""
    if not isinstance(p, dict) or set(p) - {"as_of", "shocks", "loss_limit"}:
        raise HTTPException(status_code=422, detail="stress_positions_not_accepted")
    from .paper_stress import stress_paper_book
    return _guard(stress_paper_book, p.get("as_of"), p.get("shocks"),
                  p.get("loss_limit"))


@router.get("/paper/execution/collateral")
def api_paper_collateral(as_of: str, actor=Depends(_require_research_read)):
    """Cash collateral from the paper book. Other query fields are ignored."""
    from .paper_collateral import paper_collateral
    return _guard(paper_collateral, as_of)


@router.get("/paper/execution/capital")
def api_paper_capital(as_of: str, actor=Depends(_require_research_read)):
    """Book equity and stored limits. Caller strategy budgets are ignored."""
    from .paper_capital import paper_capital_usage
    return _guard(paper_capital_usage, as_of)


@router.post("/paper/execution/corporate-actions")
def api_corporate_actions(p: dict = Body(...)):
    """Apply stored master actions. The body cannot supply a ratio or dividend."""
    if not isinstance(p, dict) or set(p) - {"as_of"}:
        raise HTTPException(status_code=422, detail="corporate_action_economics_not_accepted")
    from .paper_corporate_actions import apply_paper_corporate_actions
    return _guard(apply_paper_corporate_actions, p.get("as_of"))


@router.get("/paper/execution/strategy-pnl")
def api_paper_strategy_pnl(actor=Depends(_require_research_read)):
    """Realized P&L by the stored strategy tag. Caller totals are ignored."""
    from .paper_strategy_pnl import paper_strategy_pnl
    return paper_strategy_pnl()


@router.post("/paper/execution/initialize")
def api_initialize(p: dict = Body(...)):
    limits = None
    if isinstance(p.get("limits"), dict):
        known = {
            name: p["limits"][name]
            for name in (
                "max_order_notional", "max_position_notional",
                "max_daily_loss", "max_gross_exposure",
            )
            if name in p["limits"]
        }
        limits = RiskLimits(**known) if known else RiskLimits()
    return _guard(
        initialize_paper_account, p.get("initial_cash"), limits,
        p.get("max_market_age_seconds", "300"), p.get("max_future_skew_seconds", "60"),
    )


@router.post("/paper/execution/orders")
def api_submit(p: dict = Body(...)):
    # simulate_crash is a library fault hook and is not accepted over HTTP.
    # Receive time is stamped from the server clock. A body clock is rejected.
    def submit():
        _reject_caller_clock(p)
        return submit_paper_order(
            client_order_id=p.get("client_order_id"),
            symbol=p.get("symbol"),
            side=p.get("side", ""),
            quantity=p.get("quantity"),
            price=p.get("price"),
            fee=p.get("fee", "0"),
            observed_at=p.get("observed_at"),
            now=None,
            risk_service_available=p.get("risk_service_available", True) is True,
            kill_switch_active=p.get("kill_switch_active") is True,
            live_execution=p.get("live_execution") is True,
            working=p.get("working") is True,
            strategy_id=p.get("strategy_id"),
            time_in_force=p.get("time_in_force"),
            venue=p.get("venue"),
        )
    return _guard(submit)


@router.post("/paper/execution/orders/{client_order_id}/fills")
def api_fill(client_order_id: str, p: dict = Body(...)):
    # simulate_crash is a library fault hook and is not accepted over HTTP.
    def fill():
        _reject_caller_clock(p)
        return apply_paper_fill(
            client_order_id=client_order_id,
            client_fill_id=p.get("client_fill_id"),
            quantity=p.get("quantity"),
            price=p.get("price"),
            fee=p.get("fee"),
            observed_at=p.get("observed_at"),
            now=None,
            live_execution=p.get("live_execution") is True,
        )
    return _guard(fill)


@router.post("/paper/execution/broker-reconcile")
def api_broker_reconcile(p: dict | None = Body(default=None)):
    body = p or {}
    rejected = reject_caller_supplied_book(body)
    if rejected is not None:
        return rejected
    return _guard(reconcile_broker_book, now=body.get("now"))


@router.get("/paper/execution/broker-reconcile")
def api_broker_reconciliation_history(actor=Depends(_require_research_read)):
    return _guard(broker_reconciliation_history)


@router.get("/paper/execution/reconciliation-report")
def api_reconciliation_report(actor=Depends(_require_research_read)):
    return _guard(reconciliation_report)


@router.post("/paper/execution/reconciliation-report")
def api_reconciliation_report_record():
    return _guard(reconciliation_report, record_mismatch=True)


@router.post("/paper/execution/orders/expire")
def api_expire(p: dict | None = Body(default=None)):
    payload = p or {}
    return _guard(expire_paper_orders, now=payload.get("now"))


@router.post("/paper/execution/orders/{client_order_id}/cancel")
def api_cancel(client_order_id: str, p: dict | None = Body(default=None)):
    payload = p or {}
    return _guard(
        cancel_paper_order,
        client_order_id=client_order_id,
        live_execution=payload.get("live_execution") is True,
        now=payload.get("now"),
    )


@router.post("/paper/execution/marks")
def api_marks(p: dict = Body(...)):
    def mark():
        _reject_caller_clock(p)
        return mark_to_market(p.get("marks"), observed_at=p.get("observed_at"), now=None)
    return _guard(mark)


@router.post("/paper/execution/kill-switch")
def api_kill_switch(request: Request, p: dict = Body(...)):
    """Engage freely (fail-safe direction); disengage needs risk_officer.

    The shared API token that gates this router is also the read token,
    so it must not by itself release a halted paper book -- including a
    halt latched by the control plane, which deliberately never clears
    it. Releasing requires an admin ``activate_kill_switch`` role token
    in ``X-Osiris-Admin-Authorization: Bearer ...`` (the Authorization
    header already carries the API token for the outer middleware).
    Without admin configuration the release fails closed (503); the
    operator-local library ``set_kill_switch`` remains the recovery
    path. Every attempt is audit-logged like other admin actions.
    """
    active = p.get("active")
    if active is True:
        return _guard(set_kill_switch, True)
    if active is not False:
        return _guard(set_kill_switch, active)  # invalid state -> 422
    from . import admin_centre
    from .admin_centre import AdminAuth

    auth = AdminAuth.from_environment()
    if not auth.configured:
        admin_centre.AUDIT_LOG.record(
            "unknown", "activate_kill_switch", "deny",
            "paper_kill_switch_release_admin_not_configured")
        raise HTTPException(
            status_code=503, detail="paper_kill_switch_release_not_configured")
    role = auth.resolve(request.headers.get("x-osiris-admin-authorization", ""))
    if role is None:
        admin_centre.AUDIT_LOG.record(
            "unknown", "activate_kill_switch", "deny",
            "paper_kill_switch_release_authentication_required")
        raise HTTPException(
            status_code=401,
            detail="paper_kill_switch_release_authentication_required")
    if not admin_centre.authorize(role, "activate_kill_switch", authenticated=True):
        admin_centre.AUDIT_LOG.record(
            role, "activate_kill_switch", "deny",
            "paper_kill_switch_release_permission_denied")
        raise HTTPException(
            status_code=403, detail="paper_kill_switch_release_permission_denied")
    admin_centre.AUDIT_LOG.record(
        role, "activate_kill_switch", "allow", "paper_kill_switch_released")
    return _guard(set_kill_switch, False)


@router.get("/paper/execution/snapshot")
def api_snapshot(actor=Depends(_require_research_read)):
    return _guard(snapshot)


@router.get("/paper/execution/market-data-quality")
def api_market_data_quality(actor=Depends(_require_research_read)):
    return _guard(market_data_quality)


@router.get("/paper/execution/reconcile")
def api_reconcile(actor=Depends(_require_research_read)):
    return _guard(reconcile)


@router.post("/paper/execution/recover")
def api_recover():
    return _guard(recover)


def _event_bus() -> PaperEventBus:
    return PaperEventBus(_database())


def event_bus_status() -> dict[str, Any]:
    return _event_bus().health()


def pull_bus_events(stream: str, consumer: str, limit: int = 100) -> dict[str, Any]:
    return _event_bus().pull(consumer, stream, limit=limit)


def replay_bus_events(
    stream: str, consumer: str, from_seq: int = 0, limit: int = 100,
) -> dict[str, Any]:
    return _event_bus().replay(consumer, stream, from_seq=from_seq, limit=limit)


def ack_bus_events(stream: str, consumer_id: Any, seq: Any) -> dict[str, Any]:
    if type(seq) is not int:
        raise ValueError("invalid_sequence")
    if not isinstance(consumer_id, str):
        raise ValueError("invalid_consumer_id")
    return _event_bus().ack(consumer_id, stream, seq)


@router.get("/paper/execution/event-bus")
def api_event_bus(actor=Depends(_require_research_read)):
    return _guard(event_bus_status)


@router.get("/paper/execution/events/{stream}")
def api_bus_pull(stream: str, consumer: str, limit: int = 100,
                 actor=Depends(_require_research_read)):
    return _guard(pull_bus_events, stream, consumer, limit)


@router.get("/paper/execution/events/{stream}/replay")
def api_bus_replay(stream: str, consumer: str, from_seq: int = 0, limit: int = 100,
                   actor=Depends(_require_research_read)):
    return _guard(replay_bus_events, stream, consumer, from_seq, limit)


@router.post("/paper/execution/events/{stream}/ack")
def api_bus_ack(stream: str, p: dict = Body(...)):
    return _guard(ack_bus_events, stream, p.get("consumer_id"), p.get("seq"))
