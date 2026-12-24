"""#383 compliance & surveillance fail-closed regression tests.

Paper-only: indicators are review flags, never legal determinations or
sign-offs; ``legal_review_required`` stays true and live trading stays
unauthorized in every result.
"""
from __future__ import annotations

import copy
import sqlite3

import pytest

from osiris_api.paper_execution import (
    cancel_paper_order,
    initialize_paper_account,
    submit_paper_order,
)
from osiris_api import paper_surveillance
from osiris_api.paper_surveillance import review_paper_journal
from osiris_api.phase7_market_intelligence import trade_surveillance
from osiris_api.research_lab import compliance
from osiris_api.research_lab.tenancy import TenantGuard
from osiris_api.risk import RiskLimits

CALM = [{"type": "submit", "ts": t} for t in (0, 5, 10)]


# --- research-lab compliance -------------------------------------------

def test_missing_jurisdiction_is_never_clear():
    for jurisdiction in (None, "", "  ", 7, ["IN"]):
        out = compliance.review(CALM, jurisdiction=jurisdiction)
        assert out["determination"] == "review_required"
        assert "jurisdiction_not_stated" in out["flags"]
        assert out["legal_review_required"] is True
        assert out["live_trading_authorized"] is False


def test_known_jurisdiction_normalized_and_unknown_flagged():
    assert compliance.review(CALM, jurisdiction=" in ")["determination"] == "clear"
    out = compliance.review(CALM, jurisdiction="XX")
    assert out["flags"] == ["unknown_jurisdiction"]
    assert out["jurisdiction"] == "XX"


def test_all_cancels_flagged_even_at_threshold_one():
    events = [{"type": "cancel", "ts": i * 10} for i in range(5)]
    out = compliance.review(events, cancel_ratio_threshold=1.0,
                            jurisdiction="IN")
    assert "cancel_without_submit" in out["flags"]
    events = [{"type": t, "ts": i * 10}
              for i, t in enumerate(["submit"] * 3 + ["cancel"] * 3)]
    out = compliance.review(events, cancel_ratio_threshold=1.0,
                            jurisdiction="IN")
    assert "high_cancel_ratio" in out["flags"]  # >=, not >


def test_clean_symbol_cannot_dilute_cancel_pattern_in_another():
    events = ([{"type": "submit", "ts": i * 10, "symbol": "A"}
               for i in range(100)]
              + [{"type": "cancel", "ts": 2000 + i * 10, "symbol": "B"}
                 for i in range(9)])
    out = compliance.review(events, jurisdiction="IN")
    assert out["determination"] == "review_required"
    assert "cancel_without_submit" in out["flags"]


def test_invalid_fields_and_disordered_evidence_flagged():
    base = {"type": "submit", "ts": 0}
    for bad in ({"quantity": 0}, {"quantity": float("nan")},
                {"price": -1}, {"side": "hold"}, {"ts": -5}):
        out = compliance.review([{**base, **bad}], jurisdiction="IN")
        assert out["determination"] == "review_required", bad
    out = compliance.review(
        [{"type": "submit", "ts": 10}, {"type": "submit", "ts": 5}],
        jurisdiction="IN")
    assert "events_out_of_order" in out["flags"]
    out = compliance.review(
        [{"type": "submit", "ts": 0, "id": "e1"},
         {"type": "submit", "ts": 5, "id": "e1"}], jurisdiction="IN")
    assert "duplicate_event_id" in out["flags"]


def test_possible_wash_trade_indicator():
    events = [
        {"type": "fill", "ts": 0, "account": "a1", "symbol": "X",
         "side": "buy", "price": 10, "quantity": 5},
        {"type": "fill", "ts": 5, "account": "a1", "symbol": "X",
         "side": "sell", "price": 10, "quantity": 5},
    ]
    assert "possible_wash_trade" in compliance.review(
        events, jurisdiction="IN")["flags"]
    events[1]["account"] = "a2"  # different account: no self-match
    assert "possible_wash_trade" not in compliance.review(
        events, jurisdiction="IN")["flags"]


def test_evidence_digest_binds_report_to_inputs():
    one = compliance.review(CALM, jurisdiction="IN")
    two = compliance.review(CALM, jurisdiction="IN")
    assert one["evidence_sha256"] == two["evidence_sha256"]
    changed = compliance.review(CALM + [{"type": "submit", "ts": 99}],
                                jurisdiction="IN")
    assert changed["evidence_sha256"] != one["evidence_sha256"]
    other_jurisdiction = compliance.review(CALM, jurisdiction="US")
    assert other_jurisdiction["evidence_sha256"] != one["evidence_sha256"]


# --- phase7 trade surveillance ------------------------------------------

def _events(actions, **extra):
    return [{"order_id": f"o{i}", "action": a,
             "timestamp_seconds": i * 10, "quantity": 1, **extra}
            for i, a in enumerate(actions)]


def test_phase7_cancels_without_submits_flagged():
    out = trade_surveillance(_events(["cancel"] * 10), jurisdiction="IN")
    assert any(a["indicator"] == "cancel_without_submit"
               for a in out["alerts"])
    assert out["determination"] == "review_required"


def test_phase7_cancel_ratio_not_diluted_per_order():
    actions = ["submit", "cancel"] * 10
    out = trade_surveillance(_events(actions), jurisdiction="IN")
    assert any(a["indicator"] == "high_cancel_to_submit_ratio"
               for a in out["alerts"])


def test_phase7_jurisdiction_required_for_no_indicators():
    out = trade_surveillance(_events(["submit"]))
    assert out["determination"] == "review_required"
    assert out["alerts"][0]["indicator"] == "jurisdiction_not_stated"
    assert out["legal_review_required"] is True
    assert out["live_trading_authorized"] is False
    clean = trade_surveillance(_events(["submit"]), jurisdiction="uk")
    assert clean["determination"] == "no_indicators"
    assert clean["jurisdiction"] == "UK"


def test_phase7_malformed_input_rejected_not_coerced():
    good = _events(["submit"])[0]
    for bad in ({**good, "timestamp_seconds": "0"},
                {**good, "quantity": True},
                {**good, "timestamp_seconds": -1},
                {**good, "order_id": 7},
                "not-a-dict"):
        with pytest.raises(ValueError):
            trade_surveillance([bad], jurisdiction="IN")
    for threshold in (True, "0.8", float("nan")):
        with pytest.raises(ValueError):
            trade_surveillance([good], cancel_ratio_threshold=threshold,
                               jurisdiction="IN")


# --- paper journal surveillance ------------------------------------------

NOW = "2026-11-22T15:00:00+00:00"
FRESH = "2026-11-22T14:59:30+00:00"
LIMITS = RiskLimits(max_order_notional=100_000, max_position_notional=100_000,
                    max_daily_loss=100_000, max_gross_exposure=100_000)


@pytest.fixture
def book(tmp_path, monkeypatch):
    path = tmp_path / "paper.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH",
                       str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    initialize_paper_account("100000", LIMITS)
    return path


def _order(key, *, working=False):
    return submit_paper_order(
        client_order_id=key, symbol="BTC", side="BUY", quantity="1",
        price="100", fee="0", observed_at=FRESH, now=NOW,
        risk_service_available=True, kill_switch_active=False,
        working=working)


def test_empty_journal_is_insufficient_evidence_not_clear(book):
    report = review_paper_journal()
    assert report["determination"] == "review_required"
    assert report["reason"] == "insufficient_evidence"
    assert report["legal_review_required"] is True
    assert report["jurisdiction_stated"] is False
    assert report["live_trading_authorized"] is False
    assert report["evidence_audit_head"]  # bound to verified audit chain


def test_report_binds_to_audit_head_and_moves_with_it(book):
    _order("one")
    first = review_paper_journal()
    _order("two")
    second = review_paper_journal()
    assert first["evidence_audit_seq"] < second["evidence_audit_seq"]
    assert first["evidence_audit_head"] != second["evidence_audit_head"]
    assert second["determination"] == "no_indicators"


def test_unknown_order_state_is_unavailable_not_skipped(book, monkeypatch):
    monkeypatch.setattr(paper_surveillance.ledger, "_reconcile_breaks",
                        lambda conn: [])
    _order("one", working=True)
    with sqlite3.connect(book) as conn:
        conn.execute("UPDATE paper_exec_orders SET state='mystery'")
    report = review_paper_journal()
    assert report["state"] == "unavailable"
    assert report["reason"] == "unknown_order_state"
    assert report["determination"] == "review_required"


def test_invalid_fill_record_is_unavailable_not_ignored(book, monkeypatch):
    monkeypatch.setattr(paper_surveillance.ledger, "_reconcile_breaks",
                        lambda conn: [])
    _order("one")
    with sqlite3.connect(book) as conn:
        conn.execute("UPDATE paper_exec_fills SET side='HOLD'")
    report = review_paper_journal()
    assert report["state"] == "unavailable"
    assert report["reason"] == "invalid_fill_record"


def test_expired_orders_count_toward_review(book, monkeypatch):
    monkeypatch.setattr(paper_surveillance.ledger, "_reconcile_breaks",
                        lambda conn: [])
    for name in ("a", "b", "c"):
        _order(name, working=True)
        cancel_paper_order(client_order_id=name)
    with sqlite3.connect(book) as conn:
        conn.execute("UPDATE paper_exec_orders SET state='expired' "
                     "WHERE client_order_id='a'")
    report = review_paper_journal()
    assert report["orders_reviewed"] == 3


# --- access log (tenancy) -------------------------------------------------

def test_access_log_hash_chain_detects_tampering():
    guard = TenantGuard()
    guard.register("acme", {"x": 10})
    guard.authorize("acme", "other")
    guard.consume("acme", "x", 1)
    assert guard.verify_audit_log()["pass"]
    tampered = copy.deepcopy(guard.audit_log)
    tampered[1]["allowed"] = True  # rewrite a denial as allowed
    assert not guard.verify_audit_log(tampered)["pass"]
    deleted = guard.audit_log[:1] + guard.audit_log[2:]
    assert not guard.verify_audit_log(deleted)["pass"]
    truncated = guard.verify_audit_log(guard.audit_log[1:])
    assert truncated["pass"] and truncated["truncated"] is True


def test_access_log_records_every_decision_and_never_crashes():
    guard = TenantGuard()
    guard.register("Bad Tenant!", {"x": 1})
    guard.authorize(["unhashable"], "acme")
    guard.consume(["unhashable"], "x", 1)
    with pytest.raises(ValueError):
        guard.scoped_key(["unhashable"], "k")
    guard.register("acme", {"x": 10})
    assert guard.scoped_key("acme", "data/file") == "acme:data/file"
    assert guard.parse_scoped_key("acme", "acme:data/file")["allowed"]
    assert not guard.parse_scoped_key("acme", "other:data")["allowed"]
    reasons = [(e["action"], e["allowed"]) for e in guard.audit_log]
    assert reasons == [
        ("register", False), ("access", False), ("consume:x", False),
        ("scoped_key", False), ("register", True), ("scoped_key", True),
        ("parse_scoped_key", True), ("parse_scoped_key", False)]
    assert guard.verify_audit_log()["pass"]
    assert guard.verify_audit_log("nope")["pass"] is False


def test_phase7_case_variant_group_cannot_dilute_cancel_pattern():
    events = [{"order_id": f"c{i}", "action": "submit",
               "timestamp_seconds": i * 10, "quantity": 1,
               "account": "a", "symbol": "CLEAN"} for i in range(100)]
    ts = 2000
    for symbol in ("B", "b"):
        for i in range(2):
            for action in ("submit", "cancel"):
                events.append({"order_id": f"{action}{symbol}{i}",
                               "action": action,
                               "timestamp_seconds": ts, "quantity": 1,
                               "account": "a", "symbol": symbol})
                ts += 10
    out = trade_surveillance(events, jurisdiction="IN")
    assert out["determination"] == "review_required"
    assert any(a["indicator"] == "high_cancel_to_submit_ratio"
               for a in out["alerts"])


def test_phase7_huge_int_and_malformed_identity_fail_closed():
    good = _events(["submit"])[0]
    for bad in ({**good, "timestamp_seconds": 10 ** 400},
                {**good, "quantity": 10 ** 400},
                {**good, "account": 123},
                {**good, "symbol": "  "}):
        with pytest.raises(ValueError):
            trade_surveillance([bad], jurisdiction="IN")
    with pytest.raises(ValueError):
        trade_surveillance([good], cancel_ratio_threshold=10 ** 400,
                           jurisdiction="IN")


def test_malformed_identity_evidence_is_never_clear():
    out = compliance.review(
        [{"type": "submit", "ts": 0, "account": 123, "symbol": "X"}],
        jurisdiction="IN")
    assert out["determination"] == "review_required"
    assert "invalid_account" in out["flags"]
