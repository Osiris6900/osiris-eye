"""Team5 #414/#415/#413/#348/#323: fail-closed hardening.

Truthy strings ("false"/"pending"), substring entitlements, revoked
grants, nested payment fields, future timestamps and treasury overdrafts
must never produce a plausible-looking success. Paper-only throughout;
release gates stay 3 Implemented / 14 Partial / 3 Remaining.
"""
import pytest

from osiris_api.research_lab import marketplace as mp
from osiris_api.research_lab import platform414 as p

HASH = "a" * 64


def test_governance_truthy_strings_never_approve():
    r = p.model_governance_gate(oos_passed="false", leakage_checked="no",
                                drift_psi=0.1,
                                independent_approval="pending")
    assert r["approved"] is False and r["safe_disable"] is True
    assert r["live_trading_authorized"] is False
    ok = p.model_governance_gate(oos_passed=True, leakage_checked=True,
                                 drift_psi=0.1, independent_approval=True)
    assert ok["approved"] is True


def test_rollout_unsigned_truthy_string_holds():
    r = p.rollout_gate(current_pct=1, error_rate=0, max_error_rate=0.1,
                       signed_artifact="false")
    assert r["action"] == "hold" and r["fail_closed"] is True


def test_alt_data_entitlement_is_exact_not_substring():
    rec = {"source": "licensed", "provenance": "feed-x",
           "available_at": 5, "event_at": 1}
    assert p.alt_data_admit(rec, entitled_sources="licensed-feed-x",
                            as_of=10)["pass"] is False
    assert p.alt_data_admit(rec, entitled_sources=["licensed"],
                            as_of=10)["pass"] is True
    bad_prov = {**rec, "provenance": {"vendor": "x"}}
    assert p.alt_data_admit(bad_prov, entitled_sources=["licensed"],
                            as_of=10)["pass"] is False


def test_treasury_overdraft_and_unknown_reconcile_account():
    t = p.PaperTreasury()
    assert t.post("cash", -9999, ref="r1")["pass"] is False
    assert t.post("cash", 100, ref="r2")["pass"] is True
    assert t.post("cash", -150, ref="r3")["pass"] is False  # overdraft
    assert t.post("cash", -40, ref="r4")["pass"] is True    # funded debit
    assert t.reconcile({"cash": 60, "bogus": 1})["pass"] is False
    assert t.reconcile({"cash": 60})["pass"] is True
    assert t.post("cash", 1, ref=["unhashable"])["pass"] is False


def test_future_timestamps_fail_closed_iam_and_retention():
    assert p.key_rotation_due([{"id": "k", "created_at": 99999}],
                              now=100, max_age_s=10)["pass"] is False
    rev = p.privileged_access_review(
        [{"privileged": True, "subject": "s", "last_used_at": 99999,
          "reviewed_by": "x"}], now=100, stale_after_s=10)
    assert rev["pass"] is False and rev["stale_privileged"] == ["s"]
    rep = p.retention_report(
        [{"id": "a", "created_at": 99999},
         {"id": "b", "created_at": 0, "legal_hold": "false"}],
        now=100, retention_s=10)
    assert "a" in rep["missing_timestamp"]
    assert rep["past_retention"] == ["b"]  # "false" is not a legal hold


def test_expiry_and_margin_strictness():
    assert p.expiry_settlement(1, 10, 12, 1, expired=1)["pass"] is False
    assert p.expiry_settlement(1, 10, 12, 1, expired=True)["pass"] is True
    assert p.futures_margin(0, 100, 1, 0.1, 0.05, 1000)["may_open"] is False
    assert p.futures_margin(1, 100, 1, 0, 0, 1000)["may_open"] is False


def test_simulator_malformed_book_and_negative_sell_price():
    with pytest.raises(ValueError):
        p.simulate_execution("buy", 1, 10, book=["x"])
    with pytest.raises(ValueError):
        p.simulate_execution("sell", 10, 1, book=[{"price": 10, "qty": 10}],
                             impact_bps_per_unit=100000)
    ok = p.simulate_execution("sell", 2, 1, book=[{"price": 10, "qty": 10}],
                              impact_bps_per_unit=100)
    assert ok["avg_price"] > 0 and ok["live_trading_authorized"] is False


def test_sandbox_sequence_must_be_integer():
    s = p.SandboxSession("venue")
    with pytest.raises(ValueError):
        s.connect(1.9)
    assert s.connect(1)["pass"] is True
    with pytest.raises(ValueError):
        s.apply_message(2.9)
    assert s.apply_message(2)["pass"] is True


def test_regime_thresholds_validated():
    with pytest.raises(ValueError):
        p.regime_label([0.01] * 6, vol_volatile=0.05, vol_crisis=0.02)
    with pytest.raises(ValueError):
        p.regime_label([0.01] * 6, vol_volatile=-1)


def _listing(**over):
    base = {"title": "paper strat", "summary": "research only",
            "provenance": {"author_id": "a", "strategy_id": "s",
                           "version": "1", "lineage_head_hash": HASH,
                           "backtest_fingerprint": HASH},
            "disclosure": {"risks": "r", "limitations": "l",
                           "data_sources": "d", "paper_only": True},
            "performance_claims": {"methodology": "walk-forward",
                                   "period": "2020-2024",
                                   "hypothetical": True}}
    base.update(over)
    return base


def test_marketplace_nested_payment_and_banned_claim_language():
    nested = _listing()
    nested["provenance"] = {**nested["provenance"], "price": 99}
    assert mp.validate_listing(nested)["pass"] is False
    banned = _listing()
    banned["performance_claims"] = {
        **banned["performance_claims"],
        "methodology": "guaranteed return method"}
    assert mp.validate_listing(banned)["pass"] is False
    assert mp.validate_listing(_listing())["pass"] is True
    # listing id binds claims: different claims, different id
    other = _listing()
    other["performance_claims"] = {
        **other["performance_claims"], "period": "2010-2014"}
    assert (mp.validate_listing(_listing())["listing_id"]
            != mp.validate_listing(other)["listing_id"])


def test_marketplace_revoked_grant_never_entitles():
    grant = {"user_id": "u", "listing_id": HASH, "scope": "paper_use",
             "expires_at": "2999-01-01T00:00:00Z", "revoked": True}
    kw = {"listing_id": HASH, "listing_state": "approved_for_listing",
          "user_id": "u", "action": "paper_use",
          "now": "2026-01-01T00:00:00Z"}
    assert mp.check_entitlement(grants=[grant], **kw)["entitled"] is False
    assert mp.check_entitlement(
        grants=[{**grant, "revoked": False, "status": "suspended"}],
        **kw)["entitled"] is False
    live = mp.check_entitlement(grants=[{**grant, "revoked": False}],
                                **{**kw, "action": "live_use"})
    assert live["entitled"] is False
    assert mp.check_entitlement(grants=[{**grant, "revoked": False}],
                                **kw)["entitled"] is True
