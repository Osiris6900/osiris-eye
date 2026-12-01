# services/quant-api/src/osiris_api/risk_validation/engine.py
from dataclasses import dataclass
from math import isfinite
from typing import Any, Optional, Protocol

@dataclass(frozen=True)
class ValidationError:
    field: str
    value: Any
    expected: str
    severity: str = "CRITICAL"

class OrderInputValidator:
    @staticmethod
    def validate(order_data: dict, market_data_age: float) -> list[ValidationError]:
        errors: list[ValidationError] = []
        if not isinstance(order_data, dict):
            return [ValidationError("order_data", order_data, "dict")]
        if (isinstance(market_data_age, bool)
                or not isinstance(market_data_age, (int, float))
                or not isfinite(market_data_age)
                or market_data_age < 0):
            errors.append(ValidationError("market_data_age", market_data_age,
                                          "finite non-negative number"))
        for name in ("quantity", "price"):
            value = order_data.get(name)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not isfinite(value) or value <= 0):
                errors.append(ValidationError(name, value, "finite positive number"))
        for name in ("order_id", "symbol"):
            value = order_data.get(name)
            if not isinstance(value, str) or not value.strip():
                errors.append(ValidationError(name, value, "non-empty string"))
        side = order_data.get("side")
        if not isinstance(side, str) or side.lower() not in ("buy", "sell"):
            errors.append(ValidationError("side", side, "buy or sell"))
        return errors

    @staticmethod
    def is_valid(errors: list[ValidationError]) -> bool:
        return not errors

class PortfolioRiskChecker(Protocol):
    def check_order(self, order_dict: dict, market_data_age: float) -> dict[str, Any]:
        ...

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
            try:
                portfolio_checks = self._portfolio_gate.check_order(order_dict, market_data_age)
                if not isinstance(portfolio_checks, dict):
                    return RiskResult(False, "Malformed response from portfolio risk checker", ["portfolio_gate"])
                if portfolio_checks.get("new_risk_allowed") is None:
                    return RiskResult(False, "Malformed response from portfolio risk checker", ["portfolio_gate"])
                if portfolio_checks.get("new_risk_allowed") is not True:
                    return RiskResult(False, portfolio_checks.get("reason", "Portfolio risk check failed"), ["portfolio_gate"])
            except Exception as e:
                return RiskResult(False, f"Checker exception: {str(e)}", ["portfolio_gate"])
        else:
            return RiskResult(False, "Portfolio risk gate is missing", ["portfolio_gate"])

        return RiskResult(True, "Order is allowed", ["input_validation", "kill_switch", "data_freshness", "portfolio_gate"])
