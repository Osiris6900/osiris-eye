"""#415 Autonomous research-agent sandbox budget enforcement.

The agent may only *propose* research inside a declared sandbox: bounded
steps/compute, an allow-list of tools, and a backtest fingerprint bound to
config + dataset hash + code version (reusing ``backtest_integrity``).
A result is authorized for paper research only when a named human other
than the agent approves that exact fingerprint.  No approval, a stale
fingerprint, self-approval, an unlisted tool, or any budget overrun all
fail closed; nothing here deploys a strategy or authorizes live trading.
"""
import math
from typing import Dict, Optional

from .backtest_integrity import reproducibility_fingerprint

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



HARD_CAPS = {"max_steps": 10_000, "max_compute_units": 10**9,
             "max_wall_seconds": 86_400}
# Tools that could touch execution, money or the outside world are never
# sandbox-allowable, even if a caller lists them.
FORBIDDEN_TOOLS = frozenset({
    "place_order", "live_trade", "broker", "payment", "transfer_funds",
    "send_email", "http_post", "shell", "deploy",
})


def _fail(reason, **extra):
    return {"pass": False, "authorized": False, "reason": reason,
            "live_execution": False, "live_trading_authorized": False,
            **extra}


def _positive_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and _finite(value) and value > 0)


def validate_budget(budget) -> Optional[str]:
    if not isinstance(budget, dict):
        return "budget_required"
    for name, cap in HARD_CAPS.items():
        value = budget.get(name)
        if not _positive_number(value):
            return f"invalid_{name}"
        if value > cap:
            return f"{name}_exceeds_hard_cap"
    tools = budget.get("allowed_tools")
    if not isinstance(tools, (list, tuple)) or not tools \
            or any(not isinstance(t, str) or not t.strip() for t in tools):
        return "allowed_tools_required"
    if FORBIDDEN_TOOLS.intersection(t.strip().lower() for t in tools):
        return "forbidden_tool_in_allowlist"
    return None


def evaluate_session(agent_id, steps, *, budget, backtest,
                     approval=None) -> Dict:
    """Account a proposed research session against its sandbox budget.

    ``steps``: [{tool, compute_units, wall_seconds}]; accounting stops at
    the first violation and names it.  ``backtest``: {config, dataset_hash,
    code_version, expected_fingerprint}.  ``approval``: {approver, decision,
    approved_fingerprint} — mandatory, human, not the agent, and bound to
    the computed fingerprint, before ``authorized`` can be True.
    """
    if not isinstance(agent_id, str) or not agent_id.strip():
        return _fail("agent_id_required")
    reason = validate_budget(budget)
    if reason:
        return _fail(reason)
    if not isinstance(steps, (list, tuple)) or not steps:
        return _fail("steps_required")
    if len(steps) > budget["max_steps"]:
        return _fail("steps_exceed_budget", steps=len(steps),
                     max_steps=budget["max_steps"])
    allowed = {t.strip() for t in budget["allowed_tools"]}
    total_compute = total_wall = 0.0
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            return _fail("malformed_step", step_index=index)
        tool = step.get("tool")
        if not isinstance(tool, str) or tool.strip() not in allowed:
            return _fail("tool_not_allowlisted", step_index=index, tool=tool)
        for field in ("compute_units", "wall_seconds"):
            if not _positive_number(step.get(field)):
                return _fail(f"invalid_{field}", step_index=index)
        total_compute += float(step["compute_units"])
        total_wall += float(step["wall_seconds"])
        if total_compute > budget["max_compute_units"]:
            return _fail("compute_budget_exceeded", step_index=index,
                         total_compute_units=total_compute)
        if total_wall > budget["max_wall_seconds"]:
            return _fail("wall_clock_budget_exceeded", step_index=index,
                         total_wall_seconds=total_wall)
    if not isinstance(backtest, dict):
        return _fail("backtest_binding_required")
    try:
        fingerprint = reproducibility_fingerprint(
            backtest.get("config"), backtest.get("dataset_hash"),
            backtest.get("code_version"))
    except ValueError as exc:
        return _fail(f"backtest_binding_invalid: {exc}")
    accounting = {"steps_used": len(steps),
                  "total_compute_units": total_compute,
                  "total_wall_seconds": total_wall,
                  "backtest_fingerprint": fingerprint}
    if backtest.get("expected_fingerprint") != fingerprint:
        return _fail("backtest_fingerprint_mismatch", **accounting)
    if not isinstance(approval, dict):
        return _fail("human_approval_required", **accounting)
    approver = approval.get("approver")
    if not isinstance(approver, str) or not approver.strip():
        return _fail("human_approval_required", **accounting)
    if approver.strip() == agent_id.strip():
        return _fail("self_approval_refused", **accounting)
    if approval.get("decision") != "approved":
        return _fail("human_approval_not_granted", **accounting)
    if approval.get("approved_fingerprint") != fingerprint:
        return _fail("approval_fingerprint_mismatch", **accounting)
    return {"pass": True, "authorized": True, "reason": "ok",
            "scope": "paper_research_only", "approver": approver.strip(),
            **accounting, "live_execution": False,
            "live_trading_authorized": False}
