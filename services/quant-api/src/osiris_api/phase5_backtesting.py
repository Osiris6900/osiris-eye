"""Institutional-style portfolio backtest core with explicit lag and cost assumptions.

This is a deterministic research simulator, not a fill-level execution simulator.
"""
from __future__ import annotations

from math import isfinite, sqrt
from statistics import mean, pstdev
from typing import Any

MAX_ROWS = 100_000
MAX_ASSETS = 1_000
MAX_COST_BPS = 10_000.0
MAX_PERIODS_PER_YEAR = 100_000


def _strict_number(value: Any, name: str) -> float:
    # bool/string coercion via float() is not a measured input.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be a finite number") from None
    if not isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number



def run_portfolio_backtest(
    asset_returns: list[dict[str, float]],
    target_weights: list[dict[str, float]],
    *,
    commission_bps: float = 0.0,
    spread_bps: float = 0.0,
    slippage_bps: float = 0.0,
    impact_bps: float = 0.0,
    periods_per_year: int = 252,
    max_gross_leverage: float = 1.0,
    initial_capital: float = 1_000_000.0,
) -> dict[str, Any]:
    """Apply target_weights[t-1] to asset_returns[t]; weights are signed fractions."""
    if not isinstance(asset_returns, list) or not isinstance(target_weights, list) \
            or len(asset_returns) != len(target_weights) \
            or not 3 <= len(asset_returns) <= MAX_ROWS:
        raise ValueError(
            "asset_returns and target_weights must have equal length "
            f"between 3 and {MAX_ROWS}")
    if isinstance(periods_per_year, bool) \
            or not isinstance(periods_per_year, int) \
            or not 1 <= periods_per_year <= MAX_PERIODS_PER_YEAR:
        raise ValueError("periods_per_year must be a positive integer")
    commission_bps = _strict_number(commission_bps, "commission_bps")
    spread_bps = _strict_number(spread_bps, "spread_bps")
    slippage_bps = _strict_number(slippage_bps, "slippage_bps")
    impact_bps = _strict_number(impact_bps, "impact_bps")
    max_gross_leverage = _strict_number(max_gross_leverage, "max_gross_leverage")
    initial_capital = _strict_number(initial_capital, "initial_capital")
    costs_bps = [commission_bps, spread_bps, slippage_bps, impact_bps]
    if any(not 0.0 <= x <= MAX_COST_BPS for x in costs_bps) \
            or max_gross_leverage < 0 or initial_capital <= 0:
        raise ValueError(
            "costs must be between 0 and 10000 bps, leverage non-negative; "
            "capital must be positive")
    if any(not isinstance(row, dict) for row in asset_returns + target_weights):
        raise ValueError("every return/weight row must be an object")

    assets = set(asset_returns[0])
    if not assets or len(assets) > MAX_ASSETS \
            or any(not isinstance(a, str) or not a.strip() or len(a) > 128
                   for a in assets) \
            or len({a.strip().casefold() for a in assets}) != len(assets):
        # "A"/"a" (or padded variants) are one asset; as two rows each
        # could carry its own weight/return and split the exposure.
        raise ValueError(
            "asset universe must be bounded with names unique ignoring "
            "case and padding")
    if any(set(row) != assets for row in asset_returns):
        raise ValueError("every return row must contain the same non-empty asset universe")
    if any(set(row) != assets for row in target_weights):
        raise ValueError("every weight row must match the return asset universe")
    clean_returns = []
    clean_weights = []
    for row in asset_returns:
        try:
            values = {k: _strict_number(v, "asset return")
                      for k, v in row.items()}
        except ValueError:
            raise ValueError(
                "asset returns must be finite and greater than -100%"
            ) from None
        if not all(v > -1 for v in values.values()):
            raise ValueError("asset returns must be finite and greater than -100%")
        clean_returns.append(values)
    for row in target_weights:
        try:
            values = {k: _strict_number(v, "target weight")
                      for k, v in row.items()}
        except ValueError:
            raise ValueError("target weights must be finite") from None
        gross = sum(abs(v) for v in values.values())
        if not isfinite(gross) or gross > max_gross_leverage + 1e-9:
            raise ValueError("target gross exposure exceeds max_gross_leverage")
        clean_weights.append(values)

    all_in_bps = commission_bps + spread_bps + slippage_bps + impact_bps
    portfolio_returns: list[float] = []
    turnovers: list[float] = []
    costs: list[float] = []
    previous = {asset: 0.0 for asset in assets}
    for t in range(1, len(clean_returns)):
        weights = clean_weights[t - 1]
        # Turnover is measured against the drifted holdings, not the
        # previous target: after asset A doubles, a constant 50/50
        # target still trades a third of the book to rebalance, and
        # charging zero for that understated costs.
        turnover = sum(abs(weights[a] - previous[a]) for a in assets)
        cost = turnover * all_in_bps / 10_000.0
        gross_return = sum(weights[a] * clean_returns[t][a] for a in assets)
        net_return = gross_return - cost
        if not isfinite(net_return) or net_return <= -1 \
                or not isfinite(turnover) or not isfinite(cost):
            raise ValueError("net portfolio return must be finite and greater than -100%")
        portfolio_returns.append(net_return)
        turnovers.append(turnover)
        costs.append(cost)
        growth = 1.0 + net_return
        previous = {a: weights[a] * (1.0 + clean_returns[t][a]) / growth
                    for a in assets}
        if not all(isfinite(v) for v in previous.values()):
            raise ValueError("drifted portfolio weights overflowed finite range")

    equity_curve = [initial_capital]
    peak = initial_capital
    max_drawdown = 0.0
    for ret in portfolio_returns:
        equity_curve.append(equity_curve[-1] * (1.0 + ret))
        if not isfinite(equity_curve[-1]):
            raise ValueError("equity curve overflowed finite range")
        peak = max(peak, equity_curve[-1])
        max_drawdown = max(max_drawdown, (peak - equity_curve[-1]) / peak)
    years = len(portfolio_returns) / periods_per_year
    total_return = equity_curve[-1] / initial_capital - 1.0
    try:
        cagr = (equity_curve[-1] / initial_capital) ** (1.0 / years) - 1.0 \
            if years else 0.0
        volatility = pstdev(portfolio_returns) * sqrt(periods_per_year)
        avg_return = mean(portfolio_returns)
        deviation = pstdev(portfolio_returns)
        sharpe = (avg_return / deviation * sqrt(periods_per_year)
                  if deviation > 0 else 0.0)
    except (OverflowError, ValueError):
        raise ValueError("backtest metrics overflowed finite range") from None
    if not all(isfinite(x) for x in
               (total_return, cagr, volatility, sharpe, max_drawdown,
                sum(turnovers), sum(costs))):
        raise ValueError("backtest metrics overflowed finite range")
    # Holdings are still open at the end; closing the drifted book
    # costs turnover the headline return never charged.
    liquidation_turnover = sum(abs(v) for v in previous.values())
    liquidation_cost = liquidation_turnover * all_in_bps / 10_000.0
    if not isfinite(liquidation_turnover) or not isfinite(liquidation_cost):
        raise ValueError("backtest metrics overflowed finite range")
    return {
        "periods": len(portfolio_returns),
        "assets": sorted(assets),
        "signal_alignment": "target_weights[t-1]_applied_to_returns[t]",
        "portfolio_returns": portfolio_returns,
        "equity_curve": equity_curve,
        "initial_capital": initial_capital,
        "ending_equity": equity_curve[-1],
        "total_return": total_return,
        "cagr": cagr,
        "annualized_volatility": volatility,
        "sharpe_ratio": sharpe,
        "max_drawdown": max_drawdown,
        "total_turnover": sum(turnovers),
        "average_turnover": mean(turnovers),
        "turnover_basis": "target_vs_drifted_holdings",
        "total_cost_return_fraction": sum(costs),
        "open_gross_exposure_at_end": liquidation_turnover,
        "final_liquidation_cost_fraction": liquidation_cost,
        "final_liquidation_cost_included_in_total_return": False,
        "ending_equity_after_liquidation_cost":
            equity_curve[-1] * (1.0 - liquidation_cost),
        "total_return_after_liquidation_cost":
            (1.0 + total_return) * (1.0 - liquidation_cost) - 1.0,
        "live_trading_authorized": False,
        "paper_only": True,
        "cost_assumptions_bps": {
            "commission": commission_bps, "spread": spread_bps,
            "slippage": slippage_bps, "impact": impact_bps, "all_in": all_in_bps,
        },
        "execution": "not_fill_simulated",
        "limitations": [
            "No market impact calibration, partial fills, borrow, funding, taxes or capacity model",
            "No corporate-action adjustment or delisting treatment; input returns must already be point-in-time adjusted",
            "Metrics are descriptive and are not evidence of future performance",
        ],
    }
