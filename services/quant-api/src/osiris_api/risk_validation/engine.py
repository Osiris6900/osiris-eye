# services/quant-api/src/osiris_api/risk_validation/engine.py
from dataclasses import dataclass
from math import isfinite
from typing import Any, Optional
from .input_validator import OrderInputValidator
from .portfolio_risk import PortfolioRiskChecker

@dataclass(frozen=True)
class RiskResult:
    allowed: bool
    reason: str
    checks: list[str]

class RiskEngine:
    def __init__(self, config: dict[str, Any], portfolio_gate: Optional[PortfolioRiskChecker] = None):
        threshold = config.get("stale_data_threshold_seconds")
        if (isinstance(threshold, bool) or not isinstance(threshold, (int, float))
                or not isfinite(threshold) or threshold <= 0):
            raise ValueError("stale_data_threshold_seconds must be finite and positive")
        self.stale_threshold = threshold
        self.kill_switch_active = True  # fail closed until explicitly configured
        self._portfolio_gate = portfolio_gate

    def check_order(self, order_dict: dict, market_data_age: float) -> RiskResult:
        errors = OrderInputValidator.validate(order_dict, market_data_age)
        if errors:
            return RiskResult(False, "Invalid inputs: " + ", ".join(e.field for e in errors),
                              ["input_validation"])
        if self.kill_switch_active:
            return RiskResult(False, "Kill switch active", ["kill_switch"])
        if market_data_age > self.stale_threshold:
            return RiskResult(False, "Stale market data", ["data_freshness"])

        # Integrate portfolio risk checks
        if self._portfolio_gate:
            portfolio_checks = self._portfolio_gate.check_order(order_dict, market_data_age)
            if not portfolio_checks.allowed:
                return RiskResult(False, portfolio_checks.reason, ["portfolio_gate"])
        else:
            return RiskResult(False, "Portfolio risk gate is missing", ["portfolio_gate"])

        return RiskResult(True, "Order is allowed", ["input_validation", "kill_switch", "data_freshness", "portfolio_gate"])
