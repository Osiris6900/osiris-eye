"""Round-2 bug hunt regressions: research-lab primitives must fail closed."""
import math

import pytest

from osiris_api.research_lab import (
    attribution, capital, compliance, risk, secrets, shadow,
)


def test_secrets_audit_empty_required_is_not_clear():
    out = secrets.audit({}, [])
    assert out["fail_closed"] is True


def test_secrets_redact_json_shaped_secret():
    out = secrets.redact('{"api_key": "supersecretvalue123", "ok": 1}')
    assert "supersecretvalue123" not in out


def test_secrets_redact_bare_string_secret_value():
    out = secrets.redact("leak supersecretvalue123 here", "supersecretvalue123")
    assert "supersecretvalue123" not in out


def test_brinson_bool_return_rejected():
    with pytest.raises(ValueError):
        attribution.brinson({"A": 1.0}, {"A": 1.0}, {"A": 0.1}, {"A": True})


def test_brinson_missing_weighted_return_rejected():
    # Missing return for a held segment was silently treated as 0.0.
    with pytest.raises(ValueError):
        attribution.brinson({"A": 1.0}, {"A": 1.0}, {}, {"A": 0.1})
    with pytest.raises(ValueError):
        attribution.brinson({"A": 1.0}, {"A": 1.0}, {"A": 0.1}, {})


def test_capital_whitespace_duplicate_strategy_id_rejected():
    # "s1" and " s1" each took the 0.4 cap: 80% to one strategy.
    with pytest.raises(ValueError):
        capital.risk_budget(
            [{"id": "s1", "risk_share": 0.4}, {"id": " s1", "risk_share": 0.4}],
            1000.0)


def test_compliance_unknown_event_type_is_flagged():
    out = compliance.review([{"type": "spoof", "ts": 1.0},
                             {"type": "order", "ts": 2.0}])
    assert out["determination"] == "review_required"
    assert "unknown_event_type" in out["flags"]


def test_compliance_unhashable_jurisdiction_does_not_crash():
    out = compliance.review([{"type": "order", "ts": 1.0}],
                            jurisdiction=["IN"])
    assert out["determination"] == "review_required"


def test_shadow_fill_rejects_bool_and_negative_fill():
    with pytest.raises(ValueError):
        shadow.shadow_fill("buy", True, 100)
    with pytest.raises(ValueError):
        # 20000 bps slippage on a sell produced fill_price=-100, fee<0.
        shadow.shadow_fill("sell", 10, 100, slippage_bps=20000)


def test_var_es_reject_bool_returns_and_bool_confidence():
    with pytest.raises(ValueError):
        risk.historical_var([True, 0.01, -0.02])
    with pytest.raises(ValueError):
        risk.historical_es([0.01, -0.02], confidence=True)
    with pytest.raises(ValueError):
        risk.historical_var("not-returns")


def test_stress_rejects_bool_loss_limit():
    with pytest.raises(ValueError):
        risk.stress({"A": 100.0}, {"A": -0.5}, loss_limit=True)
    with pytest.raises(ValueError):
        risk.stress({"A": 100.0}, {"A": -0.5}, loss_limit=math.nan)
