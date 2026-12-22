#!/usr/bin/env python3
"""End-to-end paper trading demo: signal -> risk -> paper order -> PnL.

PAPER-ONLY. ``live_trading_authorized=false`` always: there is no broker,
exchange, or network path in this script. Prices are a deterministic
synthetic fixture (labelled as such), never presented as market data.

Fail-closed kill switch: if the kill switch is engaged (``--kill-switch``
flag or ``OSIRIS_PAPER_KILL_SWITCH=1``), or anything asks for live trading
(``--live`` or ``OSIRIS_LIVE_TRADING_AUTHORIZED=true``), the demo refuses
before any paper order is submitted and exits non-zero.

Usage (stdlib only, from repo root):
    python3 scripts/paper_demo.py
    python3 scripts/paper_demo.py --quantity 2 --fee-bps 10 --output /tmp/paper-demo.json
    python3 scripts/paper_demo.py --kill-switch   # expect refusal, exit 2
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.independent_paper_risk import PaperRiskPolicy  # noqa: E402
from scripts.paper_order_ledger import PaperLedger  # noqa: E402

# Deterministic synthetic closes (fixture only, not market data). The dip
# then recovery makes the fast SMA cross above the slow SMA (buy signal),
# and the later fade crosses it back below (sell signal).
SYNTHETIC_CLOSES = (
    "100", "99", "98", "97", "96", "97", "99", "102", "105", "107",
    "108", "109", "110", "108", "105",
)
FAST_WINDOW = 3
SLOW_WINDOW = 5


class KillSwitchEngaged(RuntimeError):
    """Raised before any order when the fail-closed kill switch is on."""


@dataclass(frozen=True)
class Signal:
    index: int
    side: str  # "buy" | "sell"
    price: Decimal
    fast_sma: Decimal
    slow_sma: Decimal


def sma(values: list[Decimal], window: int, end: int) -> Decimal:
    chunk = values[end - window + 1 : end + 1]
    return sum(chunk) / Decimal(window)


def crossover_signals(closes: list[Decimal]) -> list[Signal]:
    """SMA crossover signals; first cross up buys, next cross down sells."""
    signals: list[Signal] = []
    holding = False
    for i in range(SLOW_WINDOW, len(closes)):
        fast_now, slow_now = sma(closes, FAST_WINDOW, i), sma(closes, SLOW_WINDOW, i)
        fast_prev = sma(closes, FAST_WINDOW, i - 1)
        slow_prev = sma(closes, SLOW_WINDOW, i - 1)
        if not holding and fast_prev <= slow_prev and fast_now > slow_now:
            signals.append(Signal(i, "buy", closes[i], fast_now, slow_now))
            holding = True
        elif holding and fast_prev >= slow_prev and fast_now < slow_now:
            signals.append(Signal(i, "sell", closes[i], fast_now, slow_now))
            holding = False
    return signals


def assert_paper_only(*, kill_switch: bool, live_requested: bool) -> None:
    env_kill = os.environ.get("OSIRIS_PAPER_KILL_SWITCH", "").strip() in ("1", "true", "yes")
    env_live = os.environ.get("OSIRIS_LIVE_TRADING_AUTHORIZED", "").strip().lower() == "true"
    if kill_switch or env_kill:
        raise KillSwitchEngaged("kill switch engaged: refusing all paper orders (fail-closed)")
    if live_requested or env_live:
        raise KillSwitchEngaged(
            "live trading is never authorized here (live_trading_authorized=false); refusing"
        )


def run_demo(
    *,
    symbol: str = "DEMO",
    quantity: Decimal = Decimal("10"),
    initial_cash: Decimal = Decimal("100000"),
    fee_bps: Decimal = Decimal("10"),
    max_order_notional: Decimal = Decimal("50000"),
    max_absolute_position: Decimal = Decimal("100"),
    kill_switch: bool = False,
    live_requested: bool = False,
) -> dict:
    """Run signal -> risk -> paper order -> PnL and return a JSON-able report."""
    assert_paper_only(kill_switch=kill_switch, live_requested=live_requested)
    if quantity <= 0 or not quantity.is_finite() or initial_cash <= 0 or fee_bps < 0:
        raise ValueError("invalid demo parameters")

    closes = [Decimal(c) for c in SYNTHETIC_CLOSES]
    signals = crossover_signals(closes)
    policy = PaperRiskPolicy(
        max_order_notional=max_order_notional,
        max_absolute_position=max_absolute_position,
    )
    ledger = PaperLedger(cash=initial_cash)

    orders = []
    for n, signal in enumerate(signals):
        # Risk gate first: a breach raises before any order exists.
        policy.check(
            side=signal.side,
            quantity=quantity,
            price=signal.price,
            current_position=ledger.positions.get(symbol, Decimal("0")),
            halted=ledger.halted,
            stale=False,
        )
        key = f"paper-demo-{n}-{signal.side}"
        ledger.submit(key, symbol, signal.side, quantity)
        fee = (quantity * signal.price * fee_bps / Decimal("10000")).quantize(Decimal("0.01"))
        ledger.fill(key, quantity, signal.price, fee)
        orders.append(
            {
                "idempotency_key": key,
                "side": signal.side,
                "quantity": str(quantity),
                "price": str(signal.price),
                "fee": str(fee),
                "state": ledger.orders[key].state.value,
                "signal": {
                    "candle_index": signal.index,
                    "fast_sma": str(signal.fast_sma.quantize(Decimal("0.0001"))),
                    "slow_sma": str(signal.slow_sma.quantize(Decimal("0.0001"))),
                },
            }
        )

    mark = closes[-1]
    position = ledger.positions.get(symbol, Decimal("0"))
    equity = ledger.cash + position * mark
    return {
        "passed": True,
        "mode": "paper_demo_synthetic_fixture",
        "paper_only": True,
        "live_trading_authorized": False,
        "kill_switch_engaged": False,
        "data_source": "deterministic synthetic fixture (not market data)",
        "symbol": symbol,
        "initial_cash": str(initial_cash),
        "orders": orders,
        "final_position": str(position),
        "mark_price": str(mark),
        "cash": str(ledger.cash),
        "fees_paid": str(ledger.fees),
        "equity": str(equity),
        "pnl": str(equity - initial_cash),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--symbol", default="DEMO")
    parser.add_argument("--quantity", type=Decimal, default=Decimal("10"))
    parser.add_argument("--initial-cash", type=Decimal, default=Decimal("100000"))
    parser.add_argument("--fee-bps", type=Decimal, default=Decimal("10"))
    parser.add_argument("--max-order-notional", type=Decimal, default=Decimal("50000"))
    parser.add_argument("--kill-switch", action="store_true",
                        help="engage the fail-closed kill switch (demo must refuse)")
    parser.add_argument("--live", action="store_true",
                        help="request live trading (always refused: paper-only)")
    parser.add_argument("--output", help="also write the JSON report to this path")
    args = parser.parse_args(argv)
    try:
        report = run_demo(
            symbol=args.symbol,
            quantity=args.quantity,
            initial_cash=args.initial_cash,
            fee_bps=args.fee_bps,
            max_order_notional=args.max_order_notional,
            kill_switch=args.kill_switch,
            live_requested=args.live,
        )
    except (KillSwitchEngaged, ValueError) as exc:
        print(json.dumps({
            "passed": False,
            "paper_only": True,
            "live_trading_authorized": False,
            "orders_submitted": 0,
            "error": str(exc),
        }))
        return 2
    text = json.dumps(report, indent=2)
    print(text)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
