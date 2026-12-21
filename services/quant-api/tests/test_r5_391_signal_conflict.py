"""#391 r5: priorities, risk overrides, idempotency, audit chain, vote hardening.

Priorities and risk overrides only restrict; nothing here authorizes live
trading. ``live_execution_authorized`` stays False on every record.
"""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor

import pytest

from osiris_api.prod_services import signal_service
from osiris_api.research_lab import signals as research_signals
from osiris_api.signal_conflict_resolver import (
    SignalConflictLedger,
    resolve_signal_conflicts,
    verify_audit_chain,
    verify_decision_record,
)


def signal(strategy_id="alpha", direction="buy", **extra):
    body = {
        "strategy_id": strategy_id,
        "model_id": "ridge-v1",
        "provenance": f"research:{strategy_id}",
        "direction": direction,
        "confidence": "1",
        "weight": "1",
        "issued_ms": 1_000,
        "horizon_ms": 5_000,
        "expires_ms": 6_000,
    }
    body.update(extra)
    return body


def book(*signals, **extra):
    payload = {"instrument": "AAPL", "as_of_ms": 2_000, "signals": list(signals)}
    payload.update(extra)
    return payload


def codes(decision):
    return [reason["code"] for reason in decision["refusal_reasons"]]


def override(**changes):
    body = {
        "override_id": "risk-halt-1",
        "action": "veto",
        "reason": "daily_loss_limit",
        "issued_ms": 1_500,
        "expires_ms": 3_000,
    }
    body.update(changes)
    return body


# --- priorities: restrict only -------------------------------------------

def test_agreeing_highest_priority_resolves_and_is_audited():
    decision = resolve_signal_conflicts(
        book(signal(priority=9), signal("beta", priority=1))
    )
    assert decision["resolution_outcome"] == "resolved"
    assert decision["resolution"] == "buy"
    assert decision["highest_priority"] == 9
    assert {row["strategy_id"]: row["priority"] for row in decision["signal_dispositions"]} == {
        "alpha": 9,
        "beta": 1,
    }
    assert decision["live_execution_authorized"] is False
    assert verify_decision_record(decision)


def test_high_priority_hold_vetoes_lower_priority_buy_consensus():
    decision = resolve_signal_conflicts(
        book(
            signal(direction="hold", priority=9),
            signal("beta", priority=1, weight="2"),
            signal("gamma", priority=1, weight="2"),
        )
    )
    assert decision["resolution_outcome"] == "refused"
    assert codes(decision) == ["priority_conflict"]
    assert decision["highest_priority"] == 9


def test_equal_highest_priority_opposition_refuses():
    decision = resolve_signal_conflicts(
        book(
            signal(direction="hold", priority=9),
            signal("beta", priority=9, weight="2"),
            signal("gamma", priority=1, weight="2"),
        )
    )
    assert decision["resolution_outcome"] == "refused"
    assert "priority_conflict" in codes(decision)


def test_priority_never_outvotes_opposing_book():
    decision = resolve_signal_conflicts(
        book(signal(priority=1_000_000), signal("beta", direction="sell", priority=0, weight="0.5"))
    )
    assert decision["resolution_outcome"] == "refused"
    assert "opposing_directions" in codes(decision)


@pytest.mark.parametrize("bad", [True, -1, 1_000_001, "9", 9.0, None])
def test_invalid_priority_refuses(bad):
    decision = resolve_signal_conflicts(
        book(signal(priority=bad), signal("beta", priority=1))
    )
    assert decision["resolution_outcome"] == "refused"
    assert "invalid_priority" in codes(decision)


def test_partial_priority_book_refuses():
    decision = resolve_signal_conflicts(book(signal(priority=9), signal("beta")))
    assert decision["resolution_outcome"] == "refused"
    assert codes(decision) == ["inconsistent_priority"]


def test_no_priority_book_keeps_v1_outcome():
    decision = resolve_signal_conflicts(book(signal(), signal("beta")))
    assert decision["resolution"] == "buy"
    assert decision["highest_priority"] is None
    assert decision["risk_override"] is None


# --- risk overrides: restrict only ----------------------------------------

@pytest.mark.parametrize(
    "action,code", [("veto", "risk_override_veto"), ("force_hold", "risk_override_force_hold")]
)
def test_active_risk_override_refuses_election_but_keeps_evidence(action, code):
    decision = resolve_signal_conflicts(
        book(signal(), signal("beta"), risk_override=override(action=action))
    )
    assert decision["resolution_outcome"] == "refused"
    assert decision["resolution"] is None
    assert codes(decision) == [code]
    assert decision["total_effective_weight"] == "2"
    assert decision["risk_override"]["override_id"] == "risk-halt-1"
    assert decision["live_execution_authorized"] is False
    assert verify_decision_record(decision)


@pytest.mark.parametrize("action", ["force_buy", "force_sell", "allow", "", None, True])
def test_override_cannot_elect_a_direction(action):
    decision = resolve_signal_conflicts(
        book(signal(), signal("beta"), risk_override=override(action=action))
    )
    assert decision["resolution_outcome"] == "refused"
    assert "invalid_risk_override_action" in codes(decision)


@pytest.mark.parametrize(
    "changes",
    [
        {"issued_ms": 2_500, "expires_ms": 3_000},  # not yet active
        {"issued_ms": 500, "expires_ms": 1_500},  # expired
    ],
)
def test_inactive_override_is_never_silently_ignored(changes):
    decision = resolve_signal_conflicts(
        book(signal(), signal("beta"), risk_override=override(**changes))
    )
    assert decision["resolution_outcome"] == "refused"
    assert codes(decision) == ["risk_override_not_active"]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "veto",
        {},
        {**override(), "live_trading_authorized": True},
        {**override(), "quantity": "1"},
        override(override_id="bad id"),
        override(reason=""),
        override(issued_ms=3_000, expires_ms=1_500),
        override(expires_ms=True),
    ],
)
def test_malformed_override_refuses(bad):
    decision = resolve_signal_conflicts(
        book(signal(), signal("beta"), risk_override=bad)
    )
    assert decision["resolution_outcome"] == "refused"
    assert decision["live_execution_authorized"] is False


# --- record hash / audit trail ---------------------------------------------

def test_record_tampering_is_detected():
    decision = resolve_signal_conflicts(book(signal(), signal("beta")))
    assert verify_decision_record(decision)
    for field, value in [
        ("resolution", "sell"),
        ("live_execution_authorized", True),
        ("orders_placed", 1),
        ("elected_strategy_ids", ["alpha"]),
    ]:
        tampered = {**decision, field: value}
        assert not verify_decision_record(tampered), field


def test_ledger_replay_is_idempotent_and_conflict_is_chained():
    ledger = SignalConflictLedger()
    request = book(signal(), signal("beta"), decision_id="decision-1")
    first = ledger.resolve(request)
    replay = ledger.resolve(copy.deepcopy(request))
    assert first["replayed"] is False
    assert replay["replayed"] is True
    assert replay["decision"] == first["decision"]
    assert replay["audit_sequence"] == first["audit_sequence"] == 1

    conflict = ledger.resolve(
        book(signal(direction="sell"), signal("beta", direction="sell"), decision_id="decision-1")
    )
    assert conflict["decision"]["resolution_outcome"] == "refused"
    assert codes(conflict["decision"]) == ["decision_id_conflict"]
    assert conflict["audit_sequence"] == 2
    assert ledger.verify() == {"valid": True, "records_checked": 2, "reasons": []}
    # Original binding is unchanged by the conflicting attempt.
    assert ledger.resolve(request)["decision"]["resolution"] == "buy"


def test_ledger_requires_decision_id_and_fails_closed_at_capacity():
    ledger = SignalConflictLedger(max_records=1)
    missing = ledger.resolve(book(signal(), signal("beta")))
    assert missing["decision"]["resolution_outcome"] == "refused"
    assert codes(missing["decision"]) == ["missing_or_invalid_decision_id"]
    assert missing["audit_sequence"] is None
    assert ledger.records() == []

    assert ledger.resolve(book(signal(), signal("beta"), decision_id="d1"))["audit_sequence"] == 1
    full = ledger.resolve(book(signal(), signal("beta"), decision_id="d2"))
    assert codes(full["decision"]) == ["ledger_capacity_exceeded"]
    assert full["audit_sequence"] is None
    assert len(ledger.records()) == 1
    assert ledger.verify()["valid"]


def test_audit_chain_tampering_and_deletion_are_detected():
    ledger = SignalConflictLedger()
    ledger.resolve(book(signal(), signal("beta"), decision_id="d1"))
    ledger.resolve(book(signal(), signal("beta"), decision_id="d2"))
    records = ledger.records()
    assert verify_audit_chain(records)["valid"]

    tampered = copy.deepcopy(records)
    tampered[0]["decision"]["resolution"] = "sell"
    assert not verify_audit_chain(tampered)["valid"]

    relinked = copy.deepcopy(records)
    relinked[1]["previous_record_sha256"] = "0" * 64
    assert "audit_chain_broken" in verify_audit_chain(relinked)["reasons"]

    assert not verify_audit_chain(records[1:])["valid"]  # head deletion
    assert not verify_audit_chain("nope")["valid"]
    # Mutating returned copies cannot rewrite stored history.
    records[0]["decision"]["resolution"] = "sell"
    assert ledger.verify()["valid"]


def test_ledger_concurrent_identical_retries_create_one_record():
    ledger = SignalConflictLedger()
    request = book(signal(), signal("beta"), decision_id="decision-race")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: ledger.resolve(copy.deepcopy(request)), range(8)))
    assert sum(not result["replayed"] for result in results) == 1
    assert len(ledger.records()) == 1
    assert ledger.verify()["valid"]


# --- float-vote primitives --------------------------------------------------

@pytest.mark.parametrize(
    "bad",
    [
        [{"direction": 1}],  # missing confidence must not default to maximum
        [{"direction": 1, "confidence": "0.5"}],
        [{"direction": 1, "confidence": True}],
        [{"direction": 1.0, "confidence": 0.5}],
        [{"direction": True, "confidence": 0.5}],
        [{"direction": 1, "confidence": 0.5, "live_trading_authorized": True}],
        [{"direction": 1, "confidence": 0.5}] * 101,
        [],
    ],
)
def test_vote_primitives_fail_closed(bad):
    with pytest.raises(ValueError):
        research_signals.resolve(bad)
    with pytest.raises(ValueError):
        signal_service.route_signals(bad, "s1")


@pytest.mark.parametrize("bad_threshold", [True, "0.1", float("nan"), -0.1, 1.1])
def test_vote_threshold_must_be_a_real_number(bad_threshold):
    with pytest.raises(ValueError):
        research_signals.resolve(
            [{"direction": 1, "confidence": 0.5}], abstain_below=bad_threshold
        )
    with pytest.raises(ValueError):
        signal_service.route_signals(
            [{"direction": 1, "confidence": 0.5}], "s1", abstain_below=bad_threshold
        )


def test_vote_primitives_still_resolve_and_stay_paper_only():
    out = research_signals.resolve(
        [{"direction": 1, "confidence": 0.8}, {"direction": -1, "confidence": 0.2}]
    )
    assert out["action"] == "buy" and out["live_trading_authorized"] is False
    routed = signal_service.route_signals([{"direction": 1, "confidence": 1}], "s1")
    assert routed["action"] == "buy" and routed["routed"] is False
    assert routed["live_trading_authorized"] is False
    with pytest.raises(ValueError):
        signal_service.route_signals([{"direction": 1, "confidence": 1}], "x" * 129)
