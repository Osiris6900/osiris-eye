from osiris_api.research_lab import capital, lifecycle, clock, quality, secrets, iam, deploy, compliance
def test_capital():
    # Cap is a ceiling: 0.6/0.4 at max_weight 0.4 allocates 400+400,
    # never renormalized back up to 500+500 (which defeated the cap).
    out = capital.risk_budget([{"id": "a", "risk_share": 0.6}, {"id": "b", "risk_share": 0.4}], 1000.0, 0.4)
    assert out["capped"] and out["allocations"] == {"a": 400.0, "b": 400.0}
    assert out["unallocated"] == 200.0
def test_lifecycle():
    # Promotion goes through shadow; direct backtest -> paper is illegal.
    assert not lifecycle.transition("backtest", "paper", backtest_passed=True, risk_approved=True)["allowed"]
    assert lifecycle.transition("backtest", "shadow", backtest_passed=True, version="v1")["allowed"]
    assert lifecycle.transition("shadow", "paper", backtest_passed=True, shadow_passed=True,
                                risk_approved=True, approved_by="risk_officer", version="v1")["allowed"]
    assert not lifecycle.transition("draft", "live", backtest_passed=True, risk_approved=True)["allowed"]
def test_clock():
    assert clock.evaluate(10)["status"] == "healthy"
    assert clock.evaluate(500)["orders_fail_closed"]
def test_quality():
    recs = [{"value": 1, "event_time": "2026-12-19T00:00:00Z"} for _ in range(10)]
    assert quality.score(recs, "2026-12-19T00:00:10Z")["pass"]
def test_secrets():
    out = secrets.audit({"A": "x"}, ["A", "B"])
    assert out["missing"] == ["B"] and out["fail_closed"]
def test_iam():
    assert iam.can(["reader"], "reader")["granted"]
    assert not iam.can([], "admin")["granted"]
def test_deploy():
    assert deploy.gate("1.0", "1.1", pinned=True, rollback_available=True,
                        environment="staging", kill_switch_armed=True)["allow"]
    assert not deploy.gate("1.0", "1.1", pinned=False, rollback_available=False)["allow"]
def test_compliance():
    ev = [{"type": "cancel", "ts": 0}, {"type": "cancel", "ts": 1}, {"type": "cancel", "ts": 2},
          {"type": "cancel", "ts": 3}, {"type": "cancel", "ts": 4}, {"type": "submit", "ts": 10}]
    assert "high_cancel_ratio" in compliance.review(ev)["flags"]
