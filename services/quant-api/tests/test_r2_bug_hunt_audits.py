"""Round-2 bug hunt: permission audits / workflow gate truthiness.

rbac_audit set()-ed a bare-string permissions value into characters, so
permissions="trade_live" produced no finding. workflow_gate bool()-ed its
checks, so every check set to the string "false" was ready for review.
Empty audits reported valid/no-findings.
"""
from osiris_api.advanced_systems import security_audit
from osiris_api.phase3_systems import rbac_audit, workflow_gate

CHECKS = ("data_quality_passed", "walk_forward_passed", "untouched_oos_passed",
          "paper_trading_passed", "risk_approval", "human_approval")


def test_workflow_gate_requires_true_not_truthy():
    out = workflow_gate({name: "false" for name in CHECKS})
    assert out["research_workflow_ready_for_review"] is False
    assert out["decision"] == "blocked"
    out = workflow_gate({name: True for name in CHECKS})
    assert out["research_workflow_ready_for_review"] is True


def test_rbac_audit_bare_string_permission_is_flagged():
    out = rbac_audit([{"principal": "x", "permissions": "trade_live"}])
    assert out["status"] == "review_required"
    assert out["findings"]


def test_empty_audits_are_not_clear():
    assert security_audit([])["status"] == "review_required"
    assert rbac_audit([])["status"] == "review_required"
    assert security_audit(
        [{"role": "analyst", "permissions": "approve_release"}]
    )["status"] == "review_required"


def test_agent_governance_empty_and_dangerous_tools_blocked():
    from osiris_api.phase10_systems import audit_agent_governance
    assert audit_agent_governance([])["status"] == "blocked"
    agent = {"agent_id": "a", "role": "research",
             "allowed_tools": ["place_live_order"],
             "human_approval_required": True, "risk_gate_bypass": False,
             "audit_logging": True}
    assert audit_agent_governance([agent])["status"] == "blocked"
    agent["allowed_tools"] = ["read"]
    agent["risk_gate_bypass"] = "false"  # truthy string, not False
    assert audit_agent_governance([agent])["status"] == "blocked"


def test_prod_shadow_book_rejects_negative_fill():
    import pytest
    from osiris_api.prod_services.shadow_service import shadow_with_book
    with pytest.raises(ValueError):
        shadow_with_book("sell", 10, {"asks": [101.0], "bids": [100.0]},
                         slippage_bps=20000)
