"""#388 Production stress testing with scenario library."""
def stress_scenarios(portfolio: dict, scenarios: dict) -> dict:
    results = {}
    for name, shocks in scenarios.items():
        pnl = sum(portfolio.get(s,0)*sh for s,sh in shocks.items())
        results[name] = {"pnl": pnl, "shocks": shocks}
    return {"scenarios": results, "portfolio": portfolio, "live_execution": False}
