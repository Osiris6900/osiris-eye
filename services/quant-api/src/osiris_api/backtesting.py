"""Small, transparent signal/return simulator; not an execution simulator."""
from __future__ import annotations

from math import isfinite
from typing import Sequence

MAX_OBSERVATIONS = 100_000
MAX_COST_BPS = 10_000.0


def _strict_number(value: object, name: str) -> float:
    # bool is an int subclass and float("0.5") coerces strings; neither
    # is a measured signal/return/cost, so both fail closed.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be a finite number") from None
    if not isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def simulate_signals(
    signals: Sequence[float],
    asset_returns: Sequence[float],
    *,
    cost_bps_per_unit_turnover: float = 0.0,
) -> dict[str, object]:
    """Apply signal[t-1] to return[t] to prevent same-period look-ahead.

    Signals are target exposures in [-1, 1]. Turnover is absolute exposure change.
    This deliberately excludes fills, market impact, funding, borrow and capacity.
    """
    if isinstance(signals, (str, bytes)) or isinstance(asset_returns, (str, bytes)) \
            or not isinstance(signals, Sequence) \
            or not isinstance(asset_returns, Sequence):
        raise ValueError("signals and asset_returns must be sequences")
    if len(signals) != len(asset_returns) or not 2 <= len(signals) <= MAX_OBSERVATIONS:
        raise ValueError(
            "signals and asset_returns must have equal length between 2 and "
            f"{MAX_OBSERVATIONS}")
    values = [_strict_number(x, "signal") for x in signals]
    returns = [_strict_number(x, "asset return") for x in asset_returns]
    if not all(-1.0 <= x <= 1.0 for x in values):
        raise ValueError("signals must be finite exposures between -1 and 1")
    if not all(x > -1.0 for x in returns):
        raise ValueError("asset returns must be finite and greater than -100%")
    cost_bps = _strict_number(cost_bps_per_unit_turnover,
                              "cost_bps_per_unit_turnover")
    if not 0.0 <= cost_bps <= MAX_COST_BPS:
        raise ValueError(
            "cost_bps_per_unit_turnover must be finite, non-negative and "
            f"at most {MAX_COST_BPS:g}")
    strategy_returns: list[float] = []
    turnovers: list[float] = []
    previous_exposure = 0.0
    for index in range(1, len(values)):
        exposure = values[index - 1]
        turnover = abs(exposure - previous_exposure)
        cost = turnover * cost_bps / 10000.0
        net = exposure * returns[index] - cost
        # A net return at/below -100% (e.g. short into a huge up move)
        # drives equity negative and makes "drawdown" exceed 1; an
        # overflowing net return is not a finite research result.
        if not isfinite(net) or net <= -1.0:
            raise ValueError(
                "strategy net return must be finite and greater than -100%")
        strategy_returns.append(net)
        turnovers.append(turnover)
        previous_exposure = exposure
    equity = 1.0
    peak = 1.0
    max_drawdown = 0.0
    for value in strategy_returns:
        equity *= 1.0 + value
        if not isfinite(equity):
            raise ValueError("strategy equity overflowed finite range")
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)
    # The final applied exposure is still open at the end: closing it
    # costs one more unit of turnover that total_return does not
    # charge. Report it instead of letting the open position flatter
    # the result.
    liquidation_cost = abs(previous_exposure) * cost_bps / 10000.0
    return {
        "periods": len(strategy_returns),
        "strategy_returns": strategy_returns,
        "total_return": equity - 1.0,
        "max_drawdown": max_drawdown,
        "total_turnover": sum(turnovers),
        "cost_bps_per_unit_turnover": cost_bps,
        "open_exposure_at_end": previous_exposure,
        "final_liquidation_cost_fraction": liquidation_cost,
        "final_liquidation_cost_included_in_total_return": False,
        "total_return_after_liquidation_cost":
            equity * (1.0 - liquidation_cost) - 1.0,
        "signal_alignment": "signal[t-1]_applied_to_return[t]",
        "execution": "not_simulated",
        "live_trading_authorized": False,
        "paper_only": True,
    }
