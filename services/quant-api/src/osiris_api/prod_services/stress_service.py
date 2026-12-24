"""#388 Portfolio stress testing: named shock scenarios + breach report.

Deterministic, paper-only. Shocks are fractional moves bounded below by
-100%; a scenario breaches when its loss exceeds ``loss_limit`` (if given).

Fail-closed rules (a partial or malformed scenario must never read as
"no breach"):
- every scenario must shock every held symbol exactly once and must not
  shock unheld symbols (an omitted position is not a 0% move);
- keys/scenario names are non-empty strings, unique after normalisation;
- values are real finite numbers (no bools, no numeric strings);
- computed P&L / exposure must stay finite (no overflow to inf).

The built-in scenario library is a provisional, deterministic starting
point only: its magnitudes are NOT independently approved. Independent
risk sign-off on the scenario library and loss limits remains the
external closure gate for #388.
"""
import hashlib
import json
import math

# Provisional magnitudes, pending independent risk sign-off (see above).
# uniform_shock: fractional move applied to every held symbol.
# liquidity_haircut: fraction of gross exposure charged as exit cost
# (a freeze means you cannot leave at the mark, even if it barely moved).
SCENARIO_LIBRARY = {
    "crash": {"uniform_shock": -0.35, "liquidity_haircut": 0.0,
              "description": "Broad crash: every held symbol gaps down 35%."},
    "gap": {"uniform_shock": -0.18, "liquidity_haircut": 0.0,
            "description": "Overnight gap: every held symbol opens 18% lower."},
    "volatility_shock": {"uniform_shock": -0.12, "liquidity_haircut": 0.02,
                         "description": "Volatility spike: -12% marks plus a "
                                        "2%-of-gross exit-cost haircut."},
    "liquidity_freeze": {"uniform_shock": -0.05, "liquidity_haircut": 0.15,
                         "description": "Liquidity freeze: -5% marks plus a "
                                        "15%-of-gross exit-cost haircut."},
}


def _number(name, item):
    if isinstance(item, bool) or not isinstance(item, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(item)
    except OverflowError:  # huge int: invalid input, never a crash
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def _finite_map(name, value):
    if not isinstance(value, dict) or not value or len(value) > 10_000:
        raise ValueError(f"{name} must be a non-empty dict of at most "
                         "10000 entries")
    out = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{name} keys must be non-empty strings")
        symbol = key.strip().upper()
        if symbol in out:
            raise ValueError(f"{name} has duplicate symbol {symbol!r}")
        out[symbol] = _number(f"{name}[{key!r}]", item)
    return dict(sorted(out.items()))


def _loss_limit(loss_limit):
    if loss_limit is None:
        return None
    limit = _number("loss_limit", loss_limit)
    if limit < 0:
        raise ValueError("loss_limit must be finite and non-negative")
    return limit


def _digest(payload) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _evaluate(portfolio, expanded, loss_limit):
    """expanded: {name: (shocks, haircut_cost, extra_fields)} full coverage."""
    gross = sum(abs(v) for v in portfolio.values())
    if not math.isfinite(gross):
        raise ValueError("portfolio gross exposure is not finite")
    results = {}
    for name in sorted(expanded):
        shocks, haircut_cost, extra = expanded[name]
        contributions = {s: portfolio[s] * shocks[s] for s in sorted(shocks)}
        pnl = sum(contributions.values()) - haircut_cost
        if not math.isfinite(pnl) or not all(
                math.isfinite(c) for c in contributions.values()):
            raise ValueError(f"scenarios[{name!r}] P&L is not finite")
        results[name] = {
            "pnl": pnl, "loss": max(0.0, -pnl), "shocks": shocks,
            "contributions": contributions, "complete": True,
            "breach": bool(loss_limit is not None and pnl < -loss_limit),
            **extra,
        }
    worst = min(results, key=lambda n: (results[n]["pnl"], n))
    breached = sorted(n for n, r in results.items() if r["breach"])
    return {
        "scenarios": results, "portfolio": portfolio,
        "gross_exposure": gross, "net_exposure": sum(portfolio.values()),
        "worst_scenario": worst, "worst_pnl": results[worst]["pnl"],
        "loss_limit": loss_limit, "breach_count": len(breached),
        "breached_scenarios": breached,
        "input_digest": _digest({
            "portfolio": portfolio, "loss_limit": loss_limit,
            "scenarios": {n: {"shocks": expanded[n][0],
                              "haircut_cost": expanded[n][1]}
                          for n in sorted(expanded)}}),
        "live_execution": False, "live_trading_authorized": False,
        "evidence_scope": "deterministic_local_computation_"
                          "not_independent_signoff",
    }


def stress_scenarios(portfolio: dict, scenarios: dict,
                     loss_limit: float | None = None) -> dict:
    portfolio = _finite_map("portfolio", portfolio)
    if not isinstance(scenarios, dict) or not scenarios \
            or len(scenarios) > 500:
        raise ValueError("scenarios must be a non-empty dict of at most "
                         "500 entries")
    loss_limit = _loss_limit(loss_limit)
    expanded, seen = {}, set()
    for name, shocks in scenarios.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("scenario names must be non-empty strings")
        name = name.strip()
        # "Crash"/"crash" are one scenario name in a breach report.
        if name.casefold() in seen:
            raise ValueError(f"duplicate scenario {name!r}")
        seen.add(name.casefold())
        shocks = _finite_map(f"scenarios[{name!r}]", shocks)
        if any(shock < -1.0 for shock in shocks.values()):
            raise ValueError("shocks must be >= -1.0 (-100%)")
        missing = sorted(set(portfolio) - set(shocks))
        unheld = sorted(set(shocks) - set(portfolio))
        if missing:
            raise ValueError(
                f"scenarios[{name!r}] does not shock held symbols {missing}")
        if unheld:
            raise ValueError(
                f"scenarios[{name!r}] shocks unheld symbols {unheld}")
        expanded[name] = (shocks, 0.0, {})
    return _evaluate(portfolio, expanded, loss_limit)


def run_scenario_library(portfolio: dict, loss_limit: float | None = None,
                         scenarios=None) -> dict:
    """Run the named crash/gap/volatility/liquidity-freeze library.

    ``scenarios`` optionally selects a subset by name. Magnitudes are
    provisional and unapproved; the report says so explicitly.
    """
    portfolio = _finite_map("portfolio", portfolio)
    loss_limit = _loss_limit(loss_limit)
    if scenarios is None:
        names = sorted(SCENARIO_LIBRARY)
    else:
        if not isinstance(scenarios, (list, tuple)) or not scenarios:
            raise ValueError("scenarios must be a non-empty list of names")
        names = []
        for name in scenarios:
            if not isinstance(name, str) or name.strip() not in SCENARIO_LIBRARY:
                raise ValueError(f"unknown scenario {name!r}")
            if name.strip() in names:
                raise ValueError(f"duplicate scenario {name!r}")
            names.append(name.strip())
    gross = sum(abs(v) for v in portfolio.values())
    if not math.isfinite(gross):
        raise ValueError("portfolio gross exposure is not finite")
    expanded = {}
    for name in names:
        spec = SCENARIO_LIBRARY[name]
        shocks = {s: spec["uniform_shock"] for s in portfolio}
        haircut_cost = spec["liquidity_haircut"] * gross
        expanded[name] = (shocks, haircut_cost, {
            "description": spec["description"],
            "uniform_shock": spec["uniform_shock"],
            "liquidity_haircut": spec["liquidity_haircut"],
            "haircut_cost": haircut_cost,
        })
    report = _evaluate(portfolio, expanded, loss_limit)
    report["scenario_library_approved"] = False
    report["requires_independent_risk_signoff"] = True
    return report
