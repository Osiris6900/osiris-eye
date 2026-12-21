"""#414 multi-tenancy: isolation, scoped keys, quotas, audit log."""
import pytest

from osiris_api.research_lab.tenancy import TenantGuard


def _guard():
    guard = TenantGuard()
    assert guard.register("acme", {"backtests": 10, "storage_mb": 100})["pass"]
    assert guard.register("globex", {"backtests": 5})["pass"]
    return guard


def test_cross_tenant_and_unknown_denied():
    guard = _guard()
    assert guard.authorize("acme", "acme")["allowed"]
    denied = guard.authorize("acme", "globex")
    assert not denied["allowed"] and denied["reason"] == "cross_tenant_denied"
    assert not guard.authorize("nobody", "nobody")["allowed"]
    assert denied["live_trading_authorized"] is False


def test_quota_accounting_fails_closed():
    guard = _guard()
    out = guard.consume("acme", "backtests", 7)
    assert out["allowed"] and out["remaining"] == 3
    over = guard.consume("acme", "backtests", 4)
    assert not over["allowed"] and over["reason"] == "quota_exceeded"
    # Failed charge changed nothing: the remaining 3 are still usable.
    assert guard.consume("acme", "backtests", 3)["allowed"]
    assert not guard.consume("acme", "backtests", 1)["allowed"]
    assert guard.consume("acme", "gpu_hours", 1)["reason"] == \
        "unknown_resource"
    assert guard.consume("acme", "backtests", -1)["reason"] == \
        "invalid_amount"
    assert guard.consume("nobody", "backtests", 1)["reason"] == \
        "unknown_tenant"


def test_scoped_keys_cannot_be_forged_or_escaped():
    guard = _guard()
    key = guard.scoped_key("acme", "reports/q1.json")
    assert key == "acme:reports/q1.json"
    assert guard.parse_scoped_key("acme", key)["key"] == "reports/q1.json"
    assert not guard.parse_scoped_key("globex", key)["allowed"]
    assert not guard.parse_scoped_key("acme", "reports/q1.json")["allowed"]
    for bad in ("../globex/secret", "/etc/passwd", "a//b", "globex:x", ""):
        with pytest.raises(ValueError):
            guard.scoped_key("acme", bad)


def test_registration_validation_and_audit():
    guard = TenantGuard()
    assert not guard.register("Bad Tenant!", {"x": 1})["pass"]
    assert not guard.register("acme", {})["pass"]
    assert not guard.register("acme", {"x": -1})["pass"]
    assert guard.register("acme", {"x": 1})["pass"]
    assert not guard.register("acme", {"x": 1})["pass"]  # duplicate
    guard.authorize("acme", "other")
    last = guard.audit_log[-1]
    assert {k: last[k] for k in ("tenant", "action", "allowed", "reason")} == {
        "tenant": "acme", "action": "access", "allowed": False,
        "reason": "cross_tenant_denied"}
    # #383: access log is hash-chained and every decision is recorded,
    # including the failed registrations above.
    assert guard.verify_audit_log()["pass"]
    assert [e["action"] for e in guard.audit_log].count("register") == 5
