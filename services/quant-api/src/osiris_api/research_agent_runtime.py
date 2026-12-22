"""System 26: Multi-Agent AI Research Team runtime (dedicated module).

A deterministic, approval-gated research-agent runtime:
- agents register with a role, an allow-list of tools, and a step /
  cost-unit budget that is enforced, not advisory;
- tasks form a dependency DAG (cycles and unknown dependencies fail
  closed); a failed task blocks its dependents, never silently skips;
- tools marked ``requires_approval`` pause the run in
  ``awaiting_approval`` until an explicit approval is supplied;
- execution-capable tool names (order placement, transfers, live
  trading) are refused at registration -- research only;
- every step appends to a SHA-256 hash-chained trace so a run can be
  audited / replayed from its plan.

No LLM is invoked and no external service is called by this module;
tools are caller-supplied callables (or the built-in deterministic
research tools for the HTTP evaluation endpoint). Paper-only.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from ._systems_a_common import PAPER_ONLY, correlation, finite, integer, mean, name, series

FORBIDDEN_TOOL_SUBSTRINGS = (
    "place_order", "submit_order", "live_trade", "transfer_funds",
    "withdraw", "broker", "execute_trade",
)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


class ResearchAgentRuntime:
    def __init__(self) -> None:
        self._tools: dict[str, dict[str, Any]] = {}
        self._agents: dict[str, dict[str, Any]] = {}

    def register_tool(self, tool_name: Any, fn: Callable[[dict], Any], *,
                      requires_approval: bool = False, cost_units: int = 1) -> None:
        tool = name(tool_name, "tool name")
        if any(bad in tool.lower() for bad in FORBIDDEN_TOOL_SUBSTRINGS):
            raise ValueError(f"tool {tool!r} is execution-capable; research only")
        if not callable(fn):
            raise ValueError("tool fn must be callable")
        if tool in self._tools:
            raise ValueError(f"tool {tool!r} already registered")
        self._tools[tool] = {
            "fn": fn, "requires_approval": bool(requires_approval),
            "cost_units": integer(cost_units, "cost_units", minimum=1),
        }

    def register_agent(self, agent_id: Any, role: Any, tools: Any, *,
                       max_steps: int = 20, max_cost_units: int = 100) -> None:
        agent = name(agent_id, "agent_id")
        if agent in self._agents:
            raise ValueError(f"agent {agent!r} already registered")
        if not isinstance(tools, (list, tuple)) or not tools:
            raise ValueError("agent tools must be a non-empty list")
        allowed = [name(t, "agent tool") for t in tools]
        unknown = [t for t in allowed if t not in self._tools]
        if unknown:
            raise ValueError(f"agent references unregistered tools: {unknown}")
        self._agents[agent] = {
            "role": name(role, "role"), "tools": allowed,
            "max_steps": integer(max_steps, "max_steps", minimum=1),
            "max_cost_units": integer(max_cost_units, "max_cost_units", minimum=1),
        }

    def run(self, plan: Any, *, approvals: Any = None) -> dict[str, Any]:
        if not isinstance(plan, (list, tuple)) or not plan:
            raise ValueError("plan must be a non-empty list of tasks")
        if len(plan) > 200:
            raise ValueError("at most 200 tasks per run")
        approved = set()
        if approvals is not None:
            if not isinstance(approvals, (list, tuple)):
                raise ValueError("approvals must be a list of task ids")
            approved = {name(a, "approval task id") for a in approvals}
        tasks: dict[str, dict[str, Any]] = {}
        for i, raw in enumerate(plan):
            if not isinstance(raw, dict):
                raise ValueError(f"plan[{i}] must be an object")
            task_id = name(raw.get("task_id"), f"plan[{i}].task_id")
            if task_id in tasks:
                raise ValueError(f"duplicate task_id {task_id!r}")
            agent = name(raw.get("agent_id"), f"plan[{i}].agent_id")
            if agent not in self._agents:
                raise ValueError(f"unknown agent {agent!r}")
            tool = name(raw.get("tool"), f"plan[{i}].tool")
            if tool not in self._agents[agent]["tools"]:
                raise ValueError(f"agent {agent!r} is not allowed tool {tool!r}")
            deps_raw = raw.get("depends_on") or []
            if not isinstance(deps_raw, (list, tuple)):
                raise ValueError(f"plan[{i}].depends_on must be a list")
            args = raw.get("args") or {}
            if not isinstance(args, dict):
                raise ValueError(f"plan[{i}].args must be an object")
            tasks[task_id] = {
                "task_id": task_id, "agent_id": agent, "tool": tool,
                "args": args, "depends_on": [name(d, "depends_on") for d in deps_raw],
                "status": "pending", "result": None, "error": None,
            }
        for task in tasks.values():
            unknown = [d for d in task["depends_on"] if d not in tasks]
            if unknown:
                raise ValueError(f"task {task['task_id']!r} depends on unknown {unknown}")
        order = self._topological_order(tasks)

        usage = {a: {"steps": 0, "cost_units": 0} for a in self._agents}
        trace: list[dict[str, Any]] = []
        prev_hash = "0" * 64
        for task_id in order:
            task = tasks[task_id]
            blockers = [d for d in task["depends_on"]
                        if tasks[d]["status"] != "completed"]
            if blockers:
                task["status"] = "blocked"
                task["error"] = f"dependencies not completed: {blockers}"
            else:
                agent_cfg = self._agents[task["agent_id"]]
                tool_cfg = self._tools[task["tool"]]
                used = usage[task["agent_id"]]
                if tool_cfg["requires_approval"] and task_id not in approved:
                    task["status"] = "awaiting_approval"
                elif used["steps"] + 1 > agent_cfg["max_steps"]:
                    task["status"] = "budget_exceeded"
                    task["error"] = "max_steps exceeded"
                elif used["cost_units"] + tool_cfg["cost_units"] > \
                        agent_cfg["max_cost_units"]:
                    task["status"] = "budget_exceeded"
                    task["error"] = "max_cost_units exceeded"
                else:
                    used["steps"] += 1
                    used["cost_units"] += tool_cfg["cost_units"]
                    dep_results = {d: tasks[d]["result"] for d in task["depends_on"]}
                    try:
                        task["result"] = tool_cfg["fn"](
                            {**task["args"], "_dependency_results": dep_results})
                        task["status"] = "completed"
                    except Exception as exc:  # tool failure blocks dependents
                        task["status"] = "failed"
                        task["error"] = f"{type(exc).__name__}: {exc}"
            entry = {"task_id": task_id, "agent_id": task["agent_id"],
                     "tool": task["tool"], "status": task["status"],
                     "prev_hash": prev_hash}
            entry["hash"] = hashlib.sha256(
                (prev_hash + _canonical(entry)).encode()).hexdigest()
            prev_hash = entry["hash"]
            trace.append(entry)

        statuses = [t["status"] for t in tasks.values()]
        overall = ("completed" if all(s == "completed" for s in statuses)
                   else "awaiting_approval" if "awaiting_approval" in statuses
                   else "partial")
        return {
            "system": 26, **PAPER_ONLY, "status": overall,
            "tasks": [tasks[t] for t in order],
            "agent_usage": usage, "trace": trace,
            "trace_head_hash": prev_hash,
            "autonomous_external_actions": False,
        }

    @staticmethod
    def _topological_order(tasks: dict[str, dict[str, Any]]) -> list[str]:
        order: list[str] = []
        state: dict[str, int] = {}

        def visit(task_id: str) -> None:
            mark = state.get(task_id, 0)
            if mark == 1:
                raise ValueError("plan dependency graph has a cycle")
            if mark == 2:
                return
            state[task_id] = 1
            for dep in tasks[task_id]["depends_on"]:
                visit(dep)
            state[task_id] = 2
            order.append(task_id)

        for task_id in tasks:
            visit(task_id)
        return order


def _builtin_runtime() -> ResearchAgentRuntime:
    runtime = ResearchAgentRuntime()
    runtime.register_tool(
        "summarize_series",
        lambda args: {"mean": mean(series(args.get("values"), "values")),
                      "count": len(args["values"])})
    runtime.register_tool(
        "correlate_series",
        lambda args: {"correlation": correlation(
            series(args.get("x"), "x", min_len=2),
            series(args.get("y"), "y", min_len=2))})
    runtime.register_tool(
        "scale_value",
        lambda args: {"value": finite(args.get("value"), "value")
                      * finite(args.get("factor", 1.0), "factor")},
        requires_approval=True)
    runtime.register_agent("analyst", "quant_research",
                           ["summarize_series", "correlate_series", "scale_value"])
    runtime.register_agent("reviewer", "risk_review", ["summarize_series"])
    return runtime


def run_research_plan(payload: Any) -> dict[str, Any]:
    """HTTP evaluation entry: built-in deterministic tools only."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    return _builtin_runtime().run(payload.get("plan"),
                                  approvals=payload.get("approvals"))
