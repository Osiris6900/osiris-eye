"""Team4 security sweep regressions (#384-#371 subset, paper-only).

Each test pins a fail-closed gap found auditing the merged slices:
wash-trade grouping split by account/symbol case or whitespace (#383),
inline secrets whose name is not the final segment (#374), capital caps
doubled by case-variant strategy/position names (#382), and an empty
strategy audit log verifying as a clean chain (#381). Internal
hardening only: no issue is closed and no external evidence is claimed;
#384/#380/#379/#373/#371 acceptance remains external (signed release,
independent review, hosted DR drill, MFA enrolment, sign-off).
"""
from __future__ import annotations

import pytest

from osiris_api.research_lab import capital, compliance
from osiris_api.research_lab.strategy_registry import StrategyRegistry
from osiris_api.secret_redaction import contains_secret, redact_text

T = 1000.0


def _fill(side, account, symbol, ts):
    return {"type": "fill", "side": side, "price": 10, "quantity": 5,
            "account": account, "symbol": symbol, "ts": ts}


def test_383_wash_trade_case_and_whitespace_variants_flagged():
    for buy_acct, sell_acct, buy_sym, sell_sym in (
        ("ACC1", "acc1", "AAPL", "aapl"),
        (" ACC1 ", "ACC1", " AAPL", "AAPL"),
    ):
        out = compliance.review(
            [_fill("buy", buy_acct, buy_sym, T),
             _fill("sell", sell_acct, sell_sym, T + 10)],
            jurisdiction="IN")
        assert "possible_wash_trade" in out["flags"]
        assert out["determination"] == "review_required"
        assert out["live_trading_authorized"] is False


def test_383_distinct_accounts_same_symbol_still_clear_of_wash():
    out = compliance.review(
        [_fill("buy", "ACC1", "AAPL", T),
         _fill("sell", "ACC2", "AAPL", T + 10)],
        jurisdiction="IN")
    assert "possible_wash_trade" not in out["flags"]


@pytest.mark.parametrize("line,leaked", [
    ("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
     "wJalrXUtnFEMI"),
    ("app_token_value=abcdef1234567890", "abcdef1234567890"),
    ("db_password_hash = $2b$12$abcdefghijklmnopqrstuv", "abcdefghijklmnopqrstuv"),
    ("private_key_pem = abcdef123456", "abcdef123456"),
    ("my_secret_value: abcdef123456", "abcdef123456"),
    ("refresh_token_value: abcdef123456789", "abcdef123456789"),
])
def test_374_inline_secret_name_not_final_segment_redacted(line, leaked):
    out = redact_text(line)
    assert leaked not in out
    assert "[redacted]" in out
    assert contains_secret(line)


@pytest.mark.parametrize("line", [
    "token_count = 5",
    "secret_question = blue",
    "password_policy = strict",
])
def test_374_benign_secret_prefixed_names_untouched(line):
    assert redact_text(line) == line
    assert not contains_secret(line)


def test_382_case_variant_strategy_ids_rejected():
    with pytest.raises(ValueError, match="duplicate strategy id"):
        capital.risk_budget(
            [{"id": "S1", "risk_share": 0.4},
             {"id": "s1", "risk_share": 0.4}], 1000)


def test_382_case_variant_positions_refused():
    out = capital.aggregate_exposure({"AAPL": 10, "aapl": -10}, 100)
    assert out["within_limit"] is False
    assert out["reason"] == "invalid_input"
    assert out["fail_closed"] is True
    assert out["live_trading_authorized"] is False


def test_381_empty_audit_log_never_valid():
    assert StrategyRegistry.verify_audit([])["valid"] is False
    assert StrategyRegistry.verify_audit(
        [], expected_head_hash="0" * 64)["valid"] is False
