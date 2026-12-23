#!/usr/bin/env python3
"""Unified integration pipeline: keyless ghost data -> paper book -> dashboard.

One end-to-end, PAPER-ONLY chain over the existing modules, no new
trading logic of its own:

1. keyless ghost data  -- ``osiris_api.keyless_pipeline`` live public
   ingest (Coinbase/Kraken, no API key) into the local hash-chained
   archive, then the freshness gate (``require_fresh_keyless``).
   Keyless data is ``licensed=false``: never redistributed, never
   relayed to P2P peers, and freshness never upgrades licensing.
2. AI/research signal  -- SMA-crossover candidates from
   ``scripts.paper_demo`` voted through the confidence-weighted
   ``prod_services.signal_service.route_signals``. This is a
   deterministic research signal, NOT a trained AI model
   (``trained_model=false``); an abstain/mismatch skips the order.
3. independent risk governance -- ``scripts.independent_paper_risk``
   pre-trade policy (notional/position/halt/stale) checked before any
   order exists; a rejection halts the pipeline fail-closed.
4. paper order/fill    -- ``scripts.paper_order_ledger.PaperLedger``
   simulated fills at archived bar closes. No broker, no exchange,
   no network order path: ``live_trading_authorized=false`` always.
5. TCA                 -- ``prod_services.tca_service.tca_estimate``
   square-root impact heuristic, honestly labelled uncalibrated.
6. portfolio accounting/reconciliation -- cash/position/equity/PnL
   from the ledger, independently recomputed from the fills and
   reconciled with ``prod_services.reconcile_service.reconcile``
   (audit hash over both states).
7. dashboard status    -- ``keyless_pipeline.archive_summary``
   dashboard projection plus this run's status summary.

Between signal and risk, the dedicated-systems gate
(``osiris_api.dedicated_systems_pipeline``) runs Systems
38/49/56/58/61/63 over this run's real bars/signals: PIT provenance
(38), formal verification (58) and the model shadow/rollback gate
(61) fail closed -- no paper order is submitted when they reject;
knowledge graph (49), local training (56) and venue intelligence
(63, honestly ineligible on keyless data, never routed) are
advisory.

Fail-closed kill switch: ``--kill-switch``, any explicit
``OSIRIS_PAPER_KILL_SWITCH`` engage value (garbage included, via
``paper_kill_switch_explicitly_engaged``), ``--live`` or
``OSIRIS_LIVE_TRADING_AUTHORIZED=true`` refuse before any ingest or
order. Stale/missing keyless data also refuses (no fabricated bars).

Usage (from repo root):
    python3 scripts/run_unified_pipeline.py
    python3 scripts/run_unified_pipeline.py --no-ingest --archive-path /tmp/a.jsonl
    python3 scripts/run_unified_pipeline.py --kill-switch   # refusal, exit 2
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.keyless_pipeline import (  # noqa: E402
    archive_summary,
    ingest_keyless,
    read_archive,
    require_fresh_keyless,
)
from osiris_api.dedicated_systems_pipeline import (  # noqa: E402
    run_dedicated_systems_stage,
)
from osiris_api.paper_kill_switch import (  # noqa: E402
    paper_kill_switch_explicitly_engaged,
)
from osiris_api.prod_services.reconcile_service import reconcile  # noqa: E402
from osiris_api.prod_services.signal_service import route_signals  # noqa: E402
from osiris_api.prod_services.tca_service import tca_estimate  # noqa: E402
from scripts.independent_paper_risk import PaperRiskPolicy  # noqa: E402
from scripts.paper_demo import KillSwitchEngaged, assert_paper_only, crossover_signals  # noqa: E402
from scripts.paper_order_ledger import PaperLedger  # noqa: E402

LABELS = {
    "paper_only": True,
    "access": "keyless",
    "licensed": False,
    "vendor_rights_verified": False,
    "redistribution_authorized": False,
    "relay_to_peers_authorized": False,
    "live_trading_authorized": False,
    "live_execution": False,
    "broker_order_submitted": False,
}
MIN_BARS_FOR_SIGNAL = 6  # slow SMA window (5) plus one prior bar


def _assert_not_killed(*, kill_switch: bool, live_requested: bool) -> None:
    # paper_demo reading (flag / 1/true/yes / live request) plus the
    # execution reading: any explicit non-disengage value halts.
    assert_paper_only(kill_switch=kill_switch, live_requested=live_requested)
    if paper_kill_switch_explicitly_engaged():
        raise KillSwitchEngaged(
            "kill switch explicitly engaged: refusing all paper orders (fail-closed)")


def _decimal(value: object) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _bars_for(records: list[dict], provider: str, symbol: str) -> list[dict]:
    bars = [r["bar"] for r in records
            if r["provider"] == provider and r["bar"].get("symbol") == symbol]
    bars.sort(key=lambda b: str(b.get("event_time")))
    return bars


def _signal_confidence(fast: Decimal, slow: Decimal) -> float:
    """Deterministic vote confidence from SMA spread; capped, never 1."""
    if slow <= 0:
        return 0.0
    spread = abs(float(fast - slow) / float(slow))
    return min(0.99, 0.5 + spread * 25.0)


def _tca(quantity: Decimal, bars: list[dict], closes: list[Decimal]) -> dict:
    volumes = [v for v in (_decimal(b.get("volume")) for b in bars)
               if v is not None and v > 0]
    if not volumes:
        return {"status": "unavailable", "reason": "no_positive_bar_volume",
                "calibrated": False, "live_trading_authorized": False}
    adv = float(sum(volumes) / Decimal(len(volumes)))  # mean 1m bar volume
    returns = [math.log(float(closes[i] / closes[i - 1]))
               for i in range(1, len(closes)) if closes[i - 1] > 0]
    sigma = statistics.pstdev(returns) if len(returns) > 1 else 0.0
    estimate = tca_estimate(float(quantity), adv, sigma)
    return {"status": "estimated", "adv_basis": "mean_archived_1m_bar_volume",
            "adv": adv, "sigma_basis": "pstdev_of_archived_bar_log_returns",
            "sigma": sigma, **estimate}


def run_unified_pipeline(
    *,
    provider: str = "coinbase-public",
    symbol: str = "BTC-USD",
    quantity: Decimal = Decimal("0.01"),
    initial_cash: Decimal = Decimal("100000"),
    fee_bps: Decimal = Decimal("10"),
    max_order_notional: Decimal = Decimal("50000"),
    max_absolute_position: Decimal = Decimal("1"),
    hours: float = 3,
    ingest: bool = True,
    archive_path: Path | None = None,
    gateway=None,
    clock=lambda: datetime.now(UTC),
    kill_switch: bool = False,
    live_requested: bool = False,
) -> dict:
    """Run the full chain and return a JSON-able report.

    Raises KillSwitchEngaged / ValueError (fail-closed, zero orders)
    for kill switch, live requests, unavailable/stale keyless data,
    a broken archive chain, or invalid parameters. A risk rejection
    returns ``passed=false`` with the orders filled before it (none
    after it). No signal is an honest ``no_signal`` completion.
    """
    _assert_not_killed(kill_switch=kill_switch, live_requested=live_requested)
    if (not quantity.is_finite() or quantity <= 0
            or not initial_cash.is_finite() or initial_cash <= 0
            or not fee_bps.is_finite() or fee_bps < 0):
        raise ValueError("invalid pipeline parameters")

    stages: list[dict] = []

    # 1. Keyless ghost data -> hash-chained archive -> freshness gate.
    ingest_result = None
    if ingest:
        ingest_result = ingest_keyless(
            providers=(provider,), symbols=(symbol,), hours=hours,
            path=archive_path, gateway=gateway, clock=clock)
    freshness = require_fresh_keyless(
        path=archive_path, providers=(provider,), symbols=(symbol,), clock=clock)
    records = read_archive(archive_path) if archive_path is not None else None
    if records is None:
        from osiris_api.keyless_pipeline import archive_path as _default_path
        records = read_archive(_default_path())
    bars = _bars_for(records, provider, symbol)
    closes: list[Decimal] = []
    for bar in bars:
        close = _decimal(bar.get("close"))
        if close is None or close <= 0:
            raise ValueError("keyless_bar_close_invalid")
        closes.append(close)
    stages.append({
        "stage": "keyless_ghost_data", "status": "fresh",
        "provider": provider, "symbol": symbol, "bars": len(bars),
        "first_event_time": bars[0].get("event_time") if bars else None,
        "last_event_time": bars[-1].get("event_time") if bars else None,
        "ingest": ingest_result, "signals_allowed": freshness["signals_allowed"],
        "licensed": False, "relay_to_peers_authorized": False,
    })

    # 2. Research signal candidates + confidence-weighted vote.
    candidates = crossover_signals(closes) if len(closes) >= MIN_BARS_FOR_SIGNAL else []
    signals = []
    for signal in candidates:
        confidence = _signal_confidence(signal.fast_sma, signal.slow_sma)
        vote = route_signals(
            [{"direction": 1 if signal.side == "buy" else -1,
              "confidence": confidence}],
            strategy_id="unified-sma-crossover")
        signals.append({
            "side": signal.side, "bar_index": signal.index,
            "price": str(signal.price), "confidence": confidence,
            "vote_action": vote["action"], "vote_net": vote["net"],
            "actionable": vote["action"] == signal.side,
        })
    stages.append({
        "stage": "ai_signal", "status": "ok" if signals else "no_signal",
        "model": "sma_crossover+confidence_weighted_vote",
        "trained_model": False, "research_only": True, "signals": signals,
    })

    # 2b. Dedicated-systems gate (38/58/61 fail-closed, 49/56/63 advisory).
    head = records[-1]["record_hash"][:12] if records else "empty"
    dedicated = run_dedicated_systems_stage(
        provider=provider, symbol=symbol, bars=bars, closes=closes,
        signals=signals, fee_bps=fee_bps, quantity=quantity,
        archive_head=head, now=clock())
    stages.append(dedicated)

    # 3-4. Independent risk governance, then paper order/fill per signal.
    policy = PaperRiskPolicy(max_order_notional=max_order_notional,
                             max_absolute_position=max_absolute_position)
    ledger = PaperLedger(cash=initial_cash)
    orders, risk_decisions = [], []
    status = "completed" if signals else "no_signal"
    if len(closes) < MIN_BARS_FOR_SIGNAL:
        status = "insufficient_bars_for_signal"
    if not dedicated["gate_passed"]:
        status = "dedicated_systems_rejected"
    for n, (signal, voted) in enumerate(zip(candidates, signals)):
        if not dedicated["gate_passed"]:
            risk_decisions.append(
                {"side": signal.side, "decision": "blocked_dedicated_gate",
                 "reasons": dedicated["gate_reasons"]})
            continue
        if not voted["actionable"]:
            risk_decisions.append({"side": signal.side, "decision": "skipped_abstain"})
            continue
        try:
            policy.check(
                side=signal.side, quantity=quantity, price=signal.price,
                current_position=ledger.positions.get(symbol, Decimal("0")),
                halted=ledger.halted, stale=not freshness["signals_allowed"])
        except ValueError as exc:
            risk_decisions.append(
                {"side": signal.side, "decision": "rejected", "reason": str(exc)})
            status = "risk_rejected"
            ledger.halt()  # fail-closed: nothing further fills
            break
        risk_decisions.append({"side": signal.side, "decision": "approved"})
        key = f"unified-{head}-{n}-{signal.side}"
        ledger.submit(key, symbol, signal.side, quantity)
        fee = (quantity * signal.price * fee_bps / Decimal("10000")).quantize(
            Decimal("0.00000001"))
        ledger.fill(key, quantity, signal.price, fee)
        orders.append({
            "idempotency_key": key, "side": signal.side,
            "quantity": str(quantity), "price": str(signal.price),
            "fee": str(fee), "state": ledger.orders[key].state.value,
        })
    stages.append({"stage": "independent_risk_governance",
                   "status": "rejected" if status == "risk_rejected" else "ok",
                   "decisions": risk_decisions,
                   "max_order_notional": str(max_order_notional),
                   "max_absolute_position": str(max_absolute_position)})
    stages.append({"stage": "paper_order_fill", "status": "ok",
                   "orders": orders, "broker_order_submitted": False})

    # 5. TCA (uncalibrated heuristic, labelled as such by the service).
    tca = _tca(quantity, bars, closes) if orders else {
        "status": "skipped_no_order", "calibrated": False,
        "live_trading_authorized": False}
    stages.append({"stage": "tca", **tca})

    # 6. Portfolio accounting + independent reconciliation from fills.
    position = ledger.positions.get(symbol, Decimal("0"))
    mark = closes[-1] if closes else Decimal("0")
    equity = ledger.cash + position * mark
    recomputed_cash, recomputed_position, recomputed_fees = initial_cash, Decimal("0"), Decimal("0")
    for order in orders:
        sign = Decimal("1") if order["side"] == "buy" else Decimal("-1")
        qty, price, fee = (Decimal(order["quantity"]), Decimal(order["price"]),
                           Decimal(order["fee"]))
        recomputed_position += sign * qty
        recomputed_cash -= sign * qty * price + fee
        recomputed_fees += fee
    ledger_state = {"cash": str(ledger.cash), "position": str(position),
                    "fees": str(ledger.fees), "orders_filled": len(orders)}
    recomputed_state = {"cash": str(recomputed_cash),
                        "position": str(recomputed_position),
                        "fees": str(recomputed_fees), "orders_filled": len(orders)}
    reconciliation = reconcile(ledger_state, recomputed_state,
                               operator="unified-pipeline")
    accounting = {
        "initial_cash": str(initial_cash), "cash": str(ledger.cash),
        "position": str(position), "mark_price": str(mark),
        "equity": str(equity), "pnl": str(equity - initial_cash),
        "fees_paid": str(ledger.fees),
        "fill_basis": "paper simulation at archived bar closes, not live execution",
    }
    stages.append({"stage": "portfolio_accounting_reconciliation",
                   "status": "converged" if reconciliation["converged"] else "diverged",
                   "accounting": accounting, "reconciliation": reconciliation})

    # 7. Dashboard status projection.
    dashboard = archive_summary(
        path=archive_path, providers=(provider,), symbols=(symbol,), clock=clock)
    passed = status in ("completed", "no_signal") \
        and reconciliation["converged"] and dedicated["gate_passed"]
    stages.append({"stage": "dashboard_status", "status": status,
                   "archive": dashboard, "orders_filled": len(orders),
                   "equity": str(equity), "pnl": str(equity - initial_cash),
                   "licensed": False, "live_trading_authorized": False})

    return {
        "schema": "osiris.unified-pipeline.v1",
        "passed": passed, "status": status, **LABELS,
        "kill_switch_engaged": False,
        "provider": provider, "symbol": symbol,
        "bars_used": len(bars), "orders": orders,
        "accounting": accounting, "tca": tca,
        "reconciliation_converged": reconciliation["converged"],
        "dedicated_systems_gate_passed": dedicated["gate_passed"],
        "dedicated_systems": dedicated["systems"],
        "stages": stages,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--provider", default="coinbase-public")
    parser.add_argument("--symbol", default="BTC-USD")
    parser.add_argument("--quantity", type=Decimal, default=Decimal("0.01"))
    parser.add_argument("--initial-cash", type=Decimal, default=Decimal("100000"))
    parser.add_argument("--fee-bps", type=Decimal, default=Decimal("10"))
    parser.add_argument("--max-order-notional", type=Decimal, default=Decimal("50000"))
    parser.add_argument("--max-absolute-position", type=Decimal, default=Decimal("1"))
    parser.add_argument("--hours", type=float, default=3)
    parser.add_argument("--archive-path", type=Path, default=None)
    parser.add_argument("--no-ingest", action="store_true",
                        help="use the existing archive only (freshness still gated)")
    parser.add_argument("--kill-switch", action="store_true",
                        help="engage the fail-closed kill switch (must refuse)")
    parser.add_argument("--live", action="store_true",
                        help="request live trading (always refused: paper-only)")
    parser.add_argument("--output", help="also write the JSON report to this path")
    args = parser.parse_args(argv)
    try:
        report = run_unified_pipeline(
            provider=args.provider, symbol=args.symbol, quantity=args.quantity,
            initial_cash=args.initial_cash, fee_bps=args.fee_bps,
            max_order_notional=args.max_order_notional,
            max_absolute_position=args.max_absolute_position, hours=args.hours,
            ingest=not args.no_ingest, archive_path=args.archive_path,
            kill_switch=args.kill_switch, live_requested=args.live)
    except (KillSwitchEngaged, ValueError) as exc:
        print(json.dumps({
            "schema": "osiris.unified-pipeline.v1", "passed": False,
            "status": "refused_fail_closed", **LABELS, "orders_submitted": 0,
            "error": str(exc)}, sort_keys=True))
        return 2
    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
