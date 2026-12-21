"""Gated legacy paper-history import (#364) — default is NO import.

The owner decision (archive / opening balances / full history / discard) is
recorded in ``docs/external-packets/364-legacy-import-decision-record.md`` and
remains blank. This module makes both import options safe and complete so a
signed decision is one flip, while enforcing the no-import default in code:

- ``plan_legacy_import`` is a read-only dry run: it hash-pins and
  replay-verifies the legacy file, quarantines anything that would not
  reconcile exactly in the canonical ledger, and writes nothing.
- ``apply_legacy_import`` refuses unless the operator environment carries the
  decision id (``OSIRIS_LEGACY_IMPORT_DECISION``), the caller repeats that id,
  the expected source SHA-256 matches the file bytes, and the confirmation
  literal is supplied. There is deliberately no HTTP route for it.
- Import only ever initializes an *uninitialized* canonical ledger in one
  transaction; it never merges into a live canonical account. Re-applying the
  same source/option/decision is an idempotent no-op.
- Imported orders are permanently labelled ``legacy_import`` (reason, audit
  payload with source hash and decision id, deterministic client ids) and
  ``limits_evaluated`` is false: no risk decision is fabricated for history.
  ``live_trading_authorized`` stays false throughout.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import paper_execution as execution
from .durable_paper_ledger import read_verified_legacy
from .paper_authority import hold_paper_authority
from .paper_ledger_paths import assert_ledgers_distinct, same_database_file
from .risk import RiskLimits

DECISION_ENV = "OSIRIS_LEGACY_IMPORT_DECISION"
CONFIRM_LITERAL = "IMPORT_LEGACY_PAPER_HISTORY"
OPTIONS = ("opening_balances", "full_history")
_DECISION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{2,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_state() -> dict[str, Any]:
    """Existing canonical import marker / initialization, read-only."""
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB", "").strip()
    if not path or path == ":memory:":
        raise ValueError("paper_execution_db_not_configured")
    assert_ledgers_distinct()
    target = Path(path).expanduser()
    if not target.is_file():
        return {"initialized": False, "import_marker": None}
    conn = sqlite3.connect(
        target.resolve().as_uri() + "?mode=ro", uri=True, timeout=15,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "paper_exec_meta" not in tables:
            return {"initialized": False, "import_marker": None}
        account = conn.execute(
            "SELECT 1 FROM paper_exec_meta WHERE id=1"
        ).fetchone()
        marker = None
        if "paper_exec_audit" in tables:
            row = conn.execute(
                "SELECT payload FROM paper_exec_audit "
                "WHERE event='legacy_import_completed' ORDER BY seq LIMIT 1"
            ).fetchone()
            if row is not None:
                try:
                    marker = json.loads(row[0])
                except ValueError:
                    marker = {"corrupt": True}
        return {"initialized": account is not None, "import_marker": marker}
    except sqlite3.Error as exc:
        raise ValueError("canonical_ledger_unreadable") from exc
    finally:
        conn.close()


def _projected(state: dict[str, Any], option: str) -> dict[str, Any]:
    """Exact canonical projection, or quarantine refusal.

    Full history must reproduce legacy cash/positions/realized exactly under
    canonical closing-settlement arithmetic; rounding dust that would change
    P&L quarantines the import instead of silently altering it. Opening
    balances carry cash and positions at average cost and reset realized
    P&L to zero — the discontinuity the decision record requires labelling.
    """
    if option == "full_history":
        cash = Fraction(state["implied_initial_cash"])
        realized = Fraction(0)
        flows: dict[str, Fraction] = {}
        allocated: dict[str, Fraction] = {}
        positions: dict[str, tuple[Fraction, Decimal]] = {}
        deltas: list[Decimal] = []
        for fill in state["fills"]:
            held, avg = positions.get(fill["symbol"], (Fraction(0), Decimal("0")))
            applied = execution._apply(
                execution._finite_decimal(cash), execution._finite_decimal(held),
                avg, fill["side"], fill["quantity"], fill["price"], fill["fee"],
                exact=True,
            )
            if applied is None:
                raise ValueError("legacy_import_quarantined:unfunded_or_oversold")
            new_cash, new_qty, new_avg, delta = applied
            cash = Fraction(new_cash)
            notional = Fraction(fill["quantity"]) * Fraction(fill["price"])
            flow = (
                -(notional + Fraction(fill["fee"])) if fill["side"] == "BUY"
                else notional - Fraction(fill["fee"])
            )
            flows[fill["symbol"]] = flows.get(fill["symbol"], Fraction(0)) + flow
            if new_qty == 0:
                delta = execution._finite_decimal(
                    flows[fill["symbol"]] - allocated.get(fill["symbol"], Fraction(0))
                )
            allocated[fill["symbol"]] = (
                allocated.get(fill["symbol"], Fraction(0)) + Fraction(delta)
            )
            realized += Fraction(delta)
            deltas.append(delta)
            if new_qty == 0:
                positions.pop(fill["symbol"], None)
            else:
                positions[fill["symbol"]] = (Fraction(new_qty), new_avg)
        if (
            cash != Fraction(state["cash"])
            or realized != Fraction(state["realized_pnl"])
            or {s: (q, a) for s, (q, a) in positions.items()}
            != {row["symbol"]: (Fraction(row["quantity"]), row["average_cost"])
                for row in state["positions"]}
            or deltas != [fill["realized_pnl"] for fill in state["fills"]]
        ):
            raise ValueError("legacy_import_quarantined:canonical_replay_mismatch")
        return {
            "initial_cash": state["implied_initial_cash"],
            "cash": state["cash"], "realized_pnl": state["realized_pnl"],
            "positions": state["positions"], "fill_count": len(state["fills"]),
            "realized_pnl_discontinuous": False,
        }
    cost_basis = sum(
        (Fraction(row["quantity"]) * Fraction(row["average_cost"])
         for row in state["positions"]),
        Fraction(0),
    )
    initial = Fraction(state["cash"]) + cost_basis
    if initial <= 0:
        raise ValueError("legacy_import_quarantined:opening_initial_cash")
    return {
        "initial_cash": execution._finite_decimal(initial),
        "cash": state["cash"], "realized_pnl": Decimal("0"),
        "positions": state["positions"], "fill_count": len(state["positions"]),
        "realized_pnl_discontinuous": True,
        "legacy_realized_pnl_not_carried": state["realized_pnl"],
    }


def plan_legacy_import(
    legacy_path: str, *, option: str,
) -> dict[str, Any]:
    """Dry-run plan. Writes nothing to either ledger."""
    if option not in OPTIONS:
        raise ValueError("legacy_import_option_invalid")
    source = Path(legacy_path).expanduser()
    if not source.is_file():
        raise ValueError("legacy_ledger_not_found")
    canonical_path = os.getenv("OSIRIS_PAPER_EXECUTION_DB", "").strip()
    if canonical_path and same_database_file(str(source), canonical_path):
        raise ValueError("paper_ledgers_alias_same_file")
    before = _sha256_file(source)
    state = read_verified_legacy(str(source))
    if state is None:
        raise ValueError("legacy_ledger_uninitialized")
    if _sha256_file(source) != before:
        raise ValueError("legacy_ledger_changed_during_plan")
    projected = _projected(state, option)
    canonical = _canonical_state()
    marker = canonical["import_marker"]
    already = bool(
        isinstance(marker, dict)
        and marker.get("source_sha256") == before
        and marker.get("option") == option
    )
    return {
        "schema": "osiris.legacy_paper_import_plan.v1",
        "option": option,
        "source_sha256": before,
        "source_fill_count": len(state["fills"]),
        "source_position_count": len(state["positions"]),
        "source_cash": str(state["cash"]),
        "source_realized_pnl": str(state["realized_pnl"]),
        "projected_initial_cash": execution._canonical(projected["initial_cash"]),
        "projected_cash": str(projected["cash"]),
        "projected_realized_pnl": str(projected["realized_pnl"]),
        "projected_positions": [
            {"symbol": row["symbol"], "quantity": str(row["quantity"]),
             "average_cost": str(row["average_cost"])}
            for row in projected["positions"]
        ],
        "projected_fill_count": projected["fill_count"],
        "realized_pnl_discontinuous": projected["realized_pnl_discontinuous"],
        "canonical_initialized": canonical["initialized"],
        "already_imported": already,
        "applicable": already or not canonical["initialized"],
        "decision_required": True,
        "source_warnings": state["warnings"],
        "live_trading_authorized": False,
    }


def _order_id(source_sha256: str, legacy_key: str) -> str:
    key_digest = hashlib.sha256(legacy_key.encode()).hexdigest()[:24]
    return f"legacy-import-{source_sha256[:16]}-{key_digest}"


def _insert_filled_order(conn, *, key, symbol, side, quantity, price, fee,
                         realized, created_at, source_sha256, decision_id,
                         option) -> None:
    qty_s = execution._canonical(quantity)
    px_s = execution._canonical(price)
    fee_s = execution._canonical(fee)
    payload = {
        "status": "filled", "reason": "legacy_import",
        "limits_evaluated": False, "state": "filled",
        "execution_mode": "immediate", "symbol": symbol, "side": side,
        "quantity": qty_s, "price": px_s, "fee": fee_s,
        "created_at": created_at, "time_in_force": "day", "expires_at": "",
        "venue": "", "live_execution": False, "broker_order_submitted": False,
        "risk_inputs": {"source": "legacy_import"},
        "legacy_import": {
            "source_sha256": source_sha256, "decision_id": decision_id,
            "option": option,
        },
    }
    audit_seq, digest = execution._append_audit(conn, "order_decided", key, payload)
    conn.execute(
        """INSERT INTO paper_exec_fills(
            seq, client_order_id, client_fill_id, symbol, side,
            quantity, price, fee, realized_pnl)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (audit_seq, key, key, symbol, side, qty_s, px_s, fee_s,
         execution._canonical(realized)),
    )
    execution._append_audit(conn, "fill_recorded", key, {
        "fill_seq": audit_seq, "client_fill_id": key,
        "risk_decision_id": digest,
        "realized_pnl": execution._canonical(realized),
        "quantity": qty_s, "price": px_s, "symbol": symbol, "side": side,
        "fee": fee_s, "state": "filled",
        "live_execution": False, "broker_order_submitted": False,
        "legacy_import": {
            "source_sha256": source_sha256, "decision_id": decision_id,
            "option": option,
        },
    })
    conn.execute(
        """INSERT INTO paper_exec_orders(
            client_order_id, symbol, side, quantity, price, fee, status, reason,
            limits_evaluated, risk_decision_id, created_at, state, filled_quantity,
            leaves_quantity, execution_mode, time_in_force, expires_at, venue)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (key, symbol, side, qty_s, px_s, fee_s, "filled", "legacy_import",
         0, digest, created_at, "filled", qty_s, "0", "immediate",
         "day", "", ""),
    )


def apply_legacy_import(
    legacy_path: str, *, option: str, decision_id: str,
    expected_source_sha256: str, confirm: str, imported_at: str,
    limits: RiskLimits | None = None,
) -> dict[str, Any]:
    """Apply a signed decision. Every gate below fails closed by default."""
    if os.getenv(DECISION_ENV, "") != decision_id or not decision_id:
        raise ValueError("legacy_import_not_authorized")
    if _DECISION_ID.fullmatch(decision_id) is None:
        raise ValueError("legacy_import_decision_id_invalid")
    if confirm != CONFIRM_LITERAL:
        raise ValueError("legacy_import_confirmation_required")
    if _SHA256.fullmatch(expected_source_sha256 or "") is None:
        raise ValueError("legacy_import_source_hash_invalid")
    stamp = execution._parse_time(imported_at)
    if stamp is None:
        raise ValueError("legacy_import_timestamp_invalid")
    imported_at = stamp.astimezone(timezone.utc).isoformat()
    plan = plan_legacy_import(legacy_path, option=option)
    if plan["source_sha256"] != expected_source_sha256:
        raise ValueError("legacy_import_source_hash_mismatch")
    if plan["already_imported"]:
        marker = _canonical_state()["import_marker"]
        if marker.get("decision_id") != decision_id:
            raise ValueError("legacy_import_already_imported_other_decision")
        return {**plan, "status": "already_imported", "rows_written": 0,
                "decision_id": decision_id}
    if plan["canonical_initialized"]:
        raise ValueError("legacy_import_canonical_already_initialized")
    source = Path(legacy_path).expanduser()
    state = read_verified_legacy(str(source))
    if state is None or _sha256_file(source) != expected_source_sha256:
        raise ValueError("legacy_import_source_hash_mismatch")
    projected = _projected(state, option)
    limits = limits or RiskLimits()
    execution._validate_limits(limits)
    initial = projected["initial_cash"]
    with execution._lock:
        conn = execution._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            hold_paper_authority(conn)
            if conn.execute(
                "SELECT 1 FROM paper_exec_meta WHERE id=1"
            ).fetchone():
                raise ValueError("legacy_import_canonical_already_initialized")
            conn.execute(
                """INSERT INTO paper_exec_meta(
                    id, initial_cash, cash, realized_pnl, kill_switch,
                    max_order_notional, max_position_notional, max_daily_loss,
                    max_gross_exposure, max_market_age_seconds,
                    max_future_skew_seconds, unrealized_pnl)
                   VALUES (1,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    execution._canonical(initial),
                    execution._canonical(projected["cash"]),
                    execution._canonical(projected["realized_pnl"]), 0,
                    execution._canonical(Decimal(str(limits.max_order_notional))),
                    execution._canonical(Decimal(str(limits.max_position_notional))),
                    execution._canonical(Decimal(str(limits.max_daily_loss))),
                    execution._canonical(Decimal(str(limits.max_gross_exposure))),
                    "300", "60", "0",
                ),
            )
            stored_policy = conn.execute(
                "SELECT * FROM paper_exec_meta WHERE id=1"
            ).fetchone()
            execution._append_audit(conn, "account_initialized", None, {
                "cash": execution._canonical(initial),
                "live_execution": False, "broker_order_submitted": False,
                "journal_schema": execution.JOURNAL_SCHEMA,
                "accounting_model": execution.CLOSING_SETTLEMENT_MODEL,
                "risk_policy": {
                    field: stored_policy[field]
                    for field in execution._JOURNAL_POLICY_FIELDS
                },
                "legacy_import": {
                    "source_sha256": expected_source_sha256,
                    "decision_id": decision_id, "option": option,
                },
            })
            if option == "full_history":
                rows = [
                    (_order_id(expected_source_sha256, fill["key"]),
                     fill["symbol"], fill["side"], fill["quantity"],
                     fill["price"], fill["fee"], fill["realized_pnl"],
                     fill["created_at"].replace(" ", "T") + "+00:00")
                    for fill in state["fills"]
                ]
            else:
                rows = [
                    (_order_id(expected_source_sha256, f"opening:{row['symbol']}"),
                     row["symbol"], "BUY", row["quantity"], row["average_cost"],
                     Decimal("0"), Decimal("0"), imported_at)
                    for row in state["positions"]
                ]
            for key, symbol, side, qty, price, fee, realized, created in rows:
                _insert_filled_order(
                    conn, key=key, symbol=symbol, side=side, quantity=qty,
                    price=price, fee=fee, realized=realized,
                    created_at=created, source_sha256=expected_source_sha256,
                    decision_id=decision_id, option=option,
                )
            for row in state["positions"]:
                conn.execute(
                    """INSERT INTO paper_exec_positions(
                        symbol, quantity, average_cost) VALUES (?,?,?)""",
                    (row["symbol"], execution._canonical(row["quantity"]),
                     execution._canonical(row["average_cost"])),
                )
            execution._append_audit(conn, "legacy_import_completed", None, {
                "source": "legacy_import",
                "source_sha256": expected_source_sha256,
                "decision_id": decision_id, "option": option,
                "imported_at": imported_at,
                "source_fill_count": len(state["fills"]),
                "imported_fill_count": len(rows),
                "cash": str(projected["cash"]),
                "realized_pnl": str(projected["realized_pnl"]),
                "realized_pnl_discontinuous":
                    projected["realized_pnl_discontinuous"],
                "live_execution": False, "broker_order_submitted": False,
                "live_trading_authorized": False,
            })
            # Reconciliation (arithmetic + journal projection) must pass
            # inside the transaction or nothing is written.
            execution._assert_ready(conn)
            if _sha256_file(source) != expected_source_sha256:
                raise ValueError("legacy_import_source_hash_mismatch")
            execution._commit(conn)
        except Exception:
            execution._rollback(conn)
            raise
        finally:
            conn.close()
    return {**plan, "status": "imported", "rows_written": len(rows),
            "decision_id": decision_id, "imported_at": imported_at}
