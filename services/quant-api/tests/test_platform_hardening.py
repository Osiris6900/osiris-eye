"""Platform-hardening deny-by-default tests (#373 #374 #377 #378 #381
#382 #383 #384). These are internal deterministic tests only; they are
not an external security review, production deployment, or DR evidence.
"""
import math

import pytest

from osiris_api.research_lab import (capital, clock, compliance, deploy,
                                     iam, lifecycle, quality, secrets)


# --- #373 IAM -------------------------------------------------------------
def test_iam_string_grants_never_substring_match():
    assert not iam.can("admin", "adm")["granted"]
    assert not iam.can("admin", "admin")["granted"]  # bare str is invalid
    assert not iam.can(["admin"], "")["granted"]
    assert not iam.can(None, "admin")["granted"]
    assert iam.can(["admin"], "admin")["granted"]


def test_iam_role_matrix_deny_by_default():
    assert iam.authorize("trader", "submit_paper_order")["allowed"]
    assert not iam.authorize("auditor", "submit_paper_order")["allowed"]
    assert not iam.authorize("analyst", "manage_users")["allowed"]
    assert not iam.authorize("superuser", "view_audit")["allowed"]
    assert not iam.authorize("admin", "submit_live_order")["allowed"]
    for role in ("admin", "trader", "analyst", "auditor"):
        assert not iam.authorize(role, "live_trade")["allowed"]


def test_iam_session_mfa_and_expiry():
    assert iam.session_valid("analyst", issued_at=0, now=10)["valid"]
    assert not iam.session_valid("admin", issued_at=0, now=10)["valid"]
    assert iam.session_valid("admin", issued_at=0, now=10,
                             mfa_verified=True)["valid"]
    assert not iam.session_valid("analyst", issued_at=0, now=99999)["valid"]
    assert not iam.session_valid("analyst", issued_at=100, now=10)["valid"]
    assert not iam.session_valid("ghost", issued_at=0, now=10)["valid"]


# --- #374 secrets ---------------------------------------------------------
def test_secrets_placeholder_and_blank_fail_closed():
    out = secrets.audit({"A": "changeme", "B": "  ", "C": "s3cr3t-value"},
                        ["A", "B", "C", "D"])
    assert out["present"] == ["C"] and out["missing"] == ["D"]
    assert sorted(out["invalid"]) == ["A", "B"] and out["fail_closed"]
    assert "s3cr3t-value" not in repr(out)


def test_secrets_redact_log_lines():
    line = "api_key=abc123 Bearer tok456 password: hunter2 keep=me"
    redacted = secrets.redact(line, ["hunter2"])
    assert "abc123" not in redacted and "tok456" not in redacted
    assert "hunter2" not in redacted and "keep=me" in redacted


# --- #378 clock / ordering ------------------------------------------------
def test_clock_invalid_input_fails_closed():
    for bad in (math.nan, math.inf, "10", None, True):
        out = clock.evaluate(bad)
        assert out["status"] == "degraded" and out["orders_fail_closed"]
    assert clock.evaluate(250)["status"] == "healthy"
    assert clock.evaluate(-251)["orders_fail_closed"]


def test_clock_sequence_requires_parsed_monotonic_events():
    ok = [{"event_time": "2026-12-19T00:00:00Z", "seq": 1},
          {"event_time": "2026-12-19T00:00:01Z", "seq": 2}]
    assert clock.ordered(ok)
    assert not clock.ordered(list(reversed(ok)))
    assert not clock.ordered([{"seq": 1}])  # missing time used to sort first
    assert not clock.ordered([{"event_time": "not-a-time"}])
    assert not clock.ordered([{"event_time": "2026-12-19T00:00:00"}])  # naive
    dup_seq = [dict(ok[0]), dict(ok[1], seq=1)]
    assert not clock.ordered(dup_seq)
    assert not clock.ordered([])


def test_clock_skew_gate():
    assert clock.skew_gate("2026-12-19T00:00:00Z",
                           "2026-12-19T00:00:00.500Z")["accepted"]
    assert not clock.skew_gate("2026-12-19T00:00:00Z",
                               "2026-12-19T00:01:00Z")["accepted"]


# --- #377 data quality ----------------------------------------------------
def _recs(n=10, **kw):
    base = {"value": 1.0, "event_time": "2026-12-19T00:00:00Z",
            "source": "fixture"}
    base.update(kw)
    return [dict(base) for _ in range(n)]


def test_quality_rejects_non_finite_and_bool_values():
    recs = _recs()
    recs[0]["value"] = math.nan
    recs[1]["value"] = True
    out = quality.score(recs, "2026-12-19T00:00:10Z")
    assert not out["pass"] and out["completeness"] == 0.8


def test_quality_future_stale_and_invalid_as_of():
    future = _recs(event_time="2026-12-19T01:00:00Z")
    out = quality.score(future, "2026-12-19T00:00:10Z")
    assert not out["pass"] and out["future"] == 10
    assert not quality.score(_recs(), "garbage")["pass"]
    assert not quality.score([], "2026-12-19T00:00:10Z")["pass"]


def test_quality_duplicate_and_conflicting_identities():
    recs = [dict(r, id=f"obs-{i}") for i, r in enumerate(_recs())]
    assert quality.score(recs, "2026-12-19T00:00:10Z")["pass"]
    dup = recs + [dict(recs[0])]
    out = quality.score(dup, "2026-12-19T00:00:10Z")
    assert not out["pass"] and out["duplicates"] == 1
    conflict = recs + [dict(recs[0], value=2.0)]
    out = quality.score(conflict, "2026-12-19T00:00:10Z")
    assert not out["pass"] and out["conflicts"] == 1


def test_quality_provenance_gate():
    recs = _recs()
    for r in recs:
        del r["source"]
    assert quality.score(recs, "2026-12-19T00:00:10Z")["pass"]
    assert not quality.score(recs, "2026-12-19T00:00:10Z",
                             require_provenance=True)["pass"]


# --- #382 capital ---------------------------------------------------------
def test_capital_cap_is_a_ceiling_not_renormalized():
    out = capital.risk_budget(
        [{"id": "a", "risk_share": 0.9}, {"id": "b", "risk_share": 0.1}],
        1000.0, 0.4)
    assert out["allocations"] == {"a": 400.0, "b": 100.0}
    assert all(v <= 400.0 for v in out["allocations"].values())


def test_capital_rejects_invalid_inputs():
    for strategies, total, cap in (
            ([{"id": "a", "risk_share": math.nan}], 1000.0, 0.4),
            ([{"id": "a", "risk_share": 0.5},
              {"id": "a", "risk_share": 0.5}], 1000.0, 0.4),
            ([{"id": "a", "risk_share": 0.5}], math.inf, 0.4),
            ([{"id": "a", "risk_share": 0.5}], 1000.0, 0.0),
            ([{"id": "a", "risk_share": 0.5}], 1000.0, 1.5),
            ([], 1000.0, 0.4),
            ([{"risk_share": 0.5}], 1000.0, 0.4)):
        with pytest.raises(ValueError):
            capital.risk_budget(strategies, total, cap)


def test_capital_aggregate_and_drawdown_fail_closed():
    assert capital.aggregate_exposure({"a": 60, "b": -30}, 100)["within_limit"]
    assert not capital.aggregate_exposure({"a": 60, "b": -50}, 100)["within_limit"]
    assert capital.aggregate_exposure({"a": math.nan}, 100)["fail_closed"]
    assert capital.drawdown_guard(80, 100, 0.2)["halt"]
    assert not capital.drawdown_guard(81, 100, 0.2)["halt"]
    assert capital.drawdown_guard(math.nan, 100, 0.2)["halt"]


# --- #381 lifecycle -------------------------------------------------------
def test_lifecycle_promotion_gates_and_rollback():
    assert not lifecycle.transition(
        "backtest", "shadow", backtest_passed=True)["allowed"]  # no version
    assert not lifecycle.transition(
        "shadow", "paper", backtest_passed=True, shadow_passed=True,
        risk_approved=True, version="v1")["allowed"]  # no approver
    out = lifecycle.transition(
        "paper", "shadow", version="v1")  # rollback needs no promotion gate
    assert out["allowed"] and out["audit_entry"]["from_state"] == "paper"
    for state in lifecycle.STATES:
        assert not lifecycle.transition(state, "live")["allowed"]
    assert not lifecycle.transition("retired", "draft")["allowed"]
    with pytest.raises(ValueError):
        lifecycle.transition("unknown", "draft")


# --- #383 compliance ------------------------------------------------------
def test_compliance_empty_or_invalid_evidence_is_not_clear():
    assert compliance.review([])["determination"] == "review_required"
    out = compliance.review([{"type": "submit"}])  # missing ts
    assert "invalid_timestamp" in out["flags"]
    assert compliance.review([{"type": "submit", "ts": 0}],
                             jurisdiction="XX")["flags"] == [
                                 "unknown_jurisdiction"]


def test_compliance_burst_needs_a_burst():
    calm = [{"type": "submit", "ts": t} for t in (0, 0.5, 5, 10)]
    # #383: clear requires a stated, known jurisdiction.
    assert compliance.review(calm, jurisdiction="IN")["determination"] == "clear"
    assert compliance.review(calm)["determination"] == "review_required"
    burst = [{"type": "submit", "ts": t / 10} for t in range(6)]
    assert "burst" in compliance.review(burst)["flags"]


# --- #384 deploy ----------------------------------------------------------
def test_deploy_requires_rollback_and_kill_switch():
    base = dict(pinned=True, rollback_available=True, environment="staging",
                kill_switch_armed=True)
    assert deploy.gate("1.0", "1.1", **base)["allow"]
    assert not deploy.gate("1.0", "1.1", pinned=True, environment="staging",
                           kill_switch_armed=True,
                           rollback_available=False)["allow"]
    assert not deploy.gate("1.0", "1.1",
                           **{**base, "kill_switch_armed": False})["allow"]
    assert not deploy.gate("", "1.1", **base)["allow"]
    assert not deploy.gate("1.0", "1.1", signed_release=False,
                           **base)["allow"]


def test_deploy_production_needs_signature_canary_and_matching_env():
    base = dict(pinned=True, rollback_available=True, kill_switch_armed=True,
                environment="production")
    assert not deploy.gate("1.0", "1.1", **base)["allow"]
    assert not deploy.gate("1.0", "1.1", signed_release=True, **base)["allow"]
    assert deploy.gate("1.0", "1.1", signed_release=True,
                       canary_passed=True, **base)["allow"]
    assert not deploy.gate("1.0", "1.1", signed_release=True,
                           canary_passed=True,
                           target_environment="staging", **base)["allow"]


def test_no_hardening_decision_authorizes_live_trading():
    decisions = [
        iam.authorize("admin", "manage_users"),
        clock.evaluate(0),
        quality.score(_recs(), "2026-12-19T00:00:10Z"),
        capital.risk_budget([{"id": "a", "risk_share": 0.1}], 100.0),
        lifecycle.transition("draft", "backtest"),
        compliance.review([{"type": "submit", "ts": 0}]),
        deploy.gate("1.0", "1.1", pinned=True, rollback_available=True,
                    environment="staging", kill_switch_armed=True),
    ]
    assert all(d["live_trading_authorized"] is False for d in decisions)
