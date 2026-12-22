"""System 26: multi-agent research-agent runtime."""
import pytest

from osiris_api.research_agent_runtime import ResearchAgentRuntime, run_research_plan


def _runtime():
    rt = ResearchAgentRuntime()
    rt.register_tool("double", lambda args: {"value": args["value"] * 2})
    rt.register_tool("publish", lambda args: {"published": True},
                     requires_approval=True)
    rt.register_agent("analyst", "quant", ["double", "publish"], max_steps=5)
    return rt


def test_dag_approval_gate_and_hash_chain():
    plan = [{"task_id": "t1", "agent_id": "analyst", "tool": "double",
             "args": {"value": 21}},
            {"task_id": "t2", "agent_id": "analyst", "tool": "publish",
             "depends_on": ["t1"]}]
    paused = _runtime().run(plan)
    assert paused["status"] == "awaiting_approval"
    assert paused["tasks"][1]["status"] == "awaiting_approval"
    done = _runtime().run(plan, approvals=["t2"])
    assert done["status"] == "completed"
    assert done["tasks"][0]["result"] == {"value": 42}
    assert done["trace"][1]["prev_hash"] == done["trace"][0]["hash"]
    assert done["autonomous_external_actions"] is False
    assert done["live_trading_authorized"] is False


def test_budget_failure_and_blocked_dependents():
    rt = ResearchAgentRuntime()
    rt.register_tool("boom", lambda args: 1 / 0)
    rt.register_tool("ok", lambda args: {"ok": True})
    rt.register_agent("a", "quant", ["boom", "ok"], max_steps=1)
    out = rt.run([{"task_id": "t1", "agent_id": "a", "tool": "boom"},
                  {"task_id": "t2", "agent_id": "a", "tool": "ok",
                   "depends_on": ["t1"]}])
    assert [t["status"] for t in out["tasks"]] == ["failed", "blocked"]


def test_runtime_fails_closed():
    rt = _runtime()
    with pytest.raises(ValueError):  # execution tool refused
        rt.register_tool("place_order_now", lambda args: {})
    with pytest.raises(ValueError):  # cycle
        rt.run([{"task_id": "t1", "agent_id": "analyst", "tool": "double",
                 "args": {"value": 1}, "depends_on": ["t2"]},
                {"task_id": "t2", "agent_id": "analyst", "tool": "double",
                 "args": {"value": 1}, "depends_on": ["t1"]}])
    with pytest.raises(ValueError):  # tool not in agent allow-list
        run_research_plan({"plan": [{"task_id": "t1", "agent_id": "reviewer",
                                     "tool": "scale_value",
                                     "args": {"value": 1}}]})
    out = run_research_plan({"plan": [{"task_id": "t1", "agent_id": "analyst",
                                       "tool": "summarize_series",
                                       "args": {"values": [1.0, 3.0]}}]})
    assert out["tasks"][0]["result"]["mean"] == 2.0
