"""#381 Strategy lifecycle — state machine, live always blocked."""
from typing import Dict
_TRANS = {"draft": {"backtest"}, "backtest": {"paper", "retired"},
          "paper": {"retired"}, "retired": set()}
def transition(state: str, target: str, *, backtest_passed: bool, risk_approved: bool) -> Dict:
    if state not in _TRANS: raise ValueError("invalid_state")
    if target == "live":
        return {"allowed": False, "reason": "live_execution_disabled", "state": state}
    if target not in _TRANS[state]:
        return {"allowed": False, "reason": "illegal_transition", "state": state}
    if target == "paper" and not (backtest_passed and risk_approved):
        return {"allowed": False, "reason": "gate_not_passed", "state": state}
    return {"allowed": True, "state": target, "live_execution": False}
