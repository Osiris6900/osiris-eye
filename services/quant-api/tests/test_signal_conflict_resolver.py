"""Fail-closed paper signal conflict policy. No live order is authorized."""

from __future__ import annotations

import importlib.util
from decimal import Inexact, localcontext
from pathlib import Path

import pytest

from osiris_api.paper_execution import LIVE_EXECUTION_ENABLED
from osiris_api.signal_conflict_resolver import (
    POLICY_VERSION,
    SCHEMA,
    resolve_signal_conflicts,
)

ROOT = Path(__file__).resolve().parents[3]
ADVISOR = ROOT / "scripts" / "advanced_risk_signal_advisors.py"


def signal(
    strategy_id="alpha",
    model_id="ridge-v1",
    provenance="research:alpha",
    direction="buy",
    confidence="1",
    weight="1",
    issued_ms=1_000,
    horizon_ms=5_000,
    expires_ms=6_000,
    **extra,
):
    body = {
        "strategy_id": strategy_id,
        "model_id": model_id,
        "provenance": provenance,
        "direction": direction,
        "confidence": confidence,
        "weight": weight,
        "issued_ms": issued_ms,
        "horizon_ms": horizon_ms,
        "expires_ms": expires_ms,
    }
    body.update(extra)
    return body


def book(*signals, instrument="AAPL", as_of_ms=2_000, **extra):
    payload = {"instrument": instrument, "as_of_ms": as_of_ms, "signals": list(signals)}
    payload.update(extra)
    return payload


def pair(direction="buy", **changes):
    """One buy plus a second signal. ``changes`` apply only to the second signal."""
    return book(
        signal(),
        signal(
            strategy_id="beta",
            model_id="ridge-v2",
            provenance="research:beta",
            direction=direction,
            **changes,
        ),
    )


def both(**changes):
    """Two agreeing buys with the same overrides."""
    return book(
        signal(**changes),
        signal(strategy_id="beta", model_id="ridge-v2", provenance="research:beta", **changes),
    )


def codes(decision):
    return [reason["code"] for reason in decision["refusal_reasons"]]


def test_agreeing_strategies_resolve_without_authorizing_live_execution():
    decision = resolve_signal_conflicts(pair())
    assert decision["schema"] == SCHEMA
    assert decision["policy_version"] == POLICY_VERSION
    assert decision["resolution_outcome"] == "resolved"
    assert decision["resolution"] == "buy"
    assert decision["refusal_reasons"] == []
    assert decision["elected_strategy_ids"] == ["alpha", "beta"]
    assert decision["elected_effective_weight"] == "2"
    assert decision["total_effective_weight"] == "2"
    assert decision["orders_placed"] == 0
    assert decision["paper_only"] is True
    assert decision["live_execution_authorized"] is False
    assert decision["live_execution_enabled"] is False
    assert {row["disposition"] for row in decision["signal_dispositions"]} == {"elected"}


def test_sell_consensus_and_hold_consensus():
    sold = resolve_signal_conflicts(both(direction="sell"))
    assert sold["resolution"] == "sell"
    assert sold["live_execution_authorized"] is False
    held = resolve_signal_conflicts(both(direction="hold"))
    assert held["resolution_outcome"] == "resolved"
    assert held["resolution"] == "hold"
    assert held["orders_placed"] == 0


def test_same_model_on_distinct_strategies_can_agree():
    decision = resolve_signal_conflicts(
        book(
            signal(model_id="shared-model"),
            signal(strategy_id="beta", model_id="shared-model", provenance="research:beta"),
        )
    )
    assert decision["resolution"] == "buy"
    assert decision["live_execution_authorized"] is False


def test_opposing_directions_are_refused_without_a_majority_override():
    decision = resolve_signal_conflicts(
        book(
            signal(weight="100"),
            signal(strategy_id="beta", model_id="m2", provenance="research:beta", direction="sell", weight="1"),
        )
    )
    assert decision["resolution_outcome"] == "refused"
    assert decision["resolution"] is None
    assert decision["elected_strategy_ids"] == []
    assert codes(decision) == ["opposing_directions"]
    reason = decision["refusal_reasons"][0]
    assert reason["buy_strategy_ids"] == ["alpha"]
    assert reason["sell_strategy_ids"] == ["beta"]
    assert reason["buy_effective_weight"] == "100"
    assert reason["sell_effective_weight"] == "1"
    assert decision["live_execution_authorized"] is False


def test_equal_effective_weights_are_a_tie():
    decision = resolve_signal_conflicts(
        book(
            signal(weight="2", confidence="0.5"),
            signal(
                strategy_id="beta",
                model_id="m2",
                provenance="research:beta",
                direction="sell",
                weight="1",
                confidence="1",
            ),
        )
    )
    assert codes(decision) == ["direction_tie"]
    assert decision["refusal_reasons"][0]["buy_effective_weight"] == "1"
    assert decision["refusal_reasons"][0]["sell_effective_weight"] == "1"
    assert decision["resolution"] is None


def test_decimal_tenths_tie_instead_of_a_binary_remainder():
    decision = resolve_signal_conflicts(
        book(
            signal(strategy_id="a", weight="0.1"),
            signal(strategy_id="b", model_id="m2", provenance="p:b", weight="0.1"),
            signal(strategy_id="c", model_id="m3", provenance="p:c", weight="0.1"),
            signal(
                strategy_id="d",
                model_id="m4",
                provenance="p:d",
                direction="sell",
                weight="0.3",
            ),
        )
    )
    assert codes(decision) == ["direction_tie"]
    assert decision["refusal_reasons"][0]["buy_effective_weight"] == "0.3"
    assert decision["refusal_reasons"][0]["sell_effective_weight"] == "0.3"


def test_decimal_tenth_weights_sum_to_the_election_threshold():
    signals = [
        signal(
            strategy_id=f"s{index}",
            model_id=f"m{index}",
            provenance=f"p:{index}",
            weight="0.1",
        )
        for index in range(10)
    ]
    decision = resolve_signal_conflicts(book(*signals))
    assert decision["resolution_outcome"] == "resolved"
    assert decision["resolution"] == "buy"
    assert decision["elected_effective_weight"] == "1"
    assert decision["live_execution_authorized"] is False


def test_stale_and_future_signals_are_refused():
    stale = resolve_signal_conflicts(both(expires_ms=1_500, horizon_ms=500))
    assert codes(stale) == ["stale_signal", "stale_signal"]
    assert stale["resolution"] is None
    future = resolve_signal_conflicts(both(issued_ms=3_000, horizon_ms=5_000, expires_ms=8_000))
    assert codes(future) == ["signal_not_yet_valid", "signal_not_yet_valid"]
    assert future["live_execution_authorized"] is False


def test_stale_opposing_book_reports_both_defects():
    decision = resolve_signal_conflicts(
        book(
            signal(expires_ms=1_500, horizon_ms=500),
            signal(
                strategy_id="beta",
                model_id="m2",
                provenance="research:beta",
                direction="sell",
                weight="2",
                expires_ms=1_500,
                horizon_ms=500,
            ),
        )
    )
    assert set(codes(decision)) == {"opposing_directions", "stale_signal"}
    assert codes(decision).count("stale_signal") == 2
    assert decision["resolution"] is None
    assert decision["live_execution_authorized"] is False


def test_missing_timestamp_and_horizon_mismatch():
    missing = signal()
    del missing["issued_ms"]
    decision = resolve_signal_conflicts(book(missing, signal(strategy_id="beta", model_id="m2", provenance="p:b")))
    assert "missing_timestamp" in codes(decision)
    assert any(reason.get("field") == "issued_ms" for reason in decision["refusal_reasons"])
    mismatched = resolve_signal_conflicts(both(expires_ms=6_001))
    assert codes(mismatched) == ["horizon_expiry_mismatch", "horizon_expiry_mismatch"]
    assert mismatched["resolution"] is None


def test_invalid_and_non_finite_weights_and_confidences_are_refused():
    cases = [
        ({"weight": "NaN"}, "non_finite_weight"),
        ({"weight": "Infinity"}, "non_finite_weight"),
        ({"weight": float("nan")}, "non_finite_weight"),
        ({"confidence": "-inf"}, "non_finite_confidence"),
        ({"confidence": float("inf")}, "non_finite_confidence"),
        ({"weight": 0.1}, "invalid_weight"),
        ({"weight": True}, "invalid_weight"),
        ({"weight": "0"}, "invalid_weight"),
        ({"weight": "-1"}, "invalid_weight"),
        ({"weight": "nope"}, "invalid_weight"),
        ({"confidence": "1.5"}, "invalid_confidence"),
        ({"confidence": "0"}, "invalid_confidence"),
    ]
    for changes, code in cases:
        other = signal(strategy_id="beta", model_id="m2", provenance="p:b")
        broken = signal(**changes)
        decision = resolve_signal_conflicts(book(broken, other))
        assert code in codes(decision), changes
        assert decision["resolution_outcome"] == "refused"
        assert decision["live_execution_authorized"] is False
        assert decision["orders_placed"] == 0


def test_duplicate_and_ambiguous_strategy_ids():
    duplicate = resolve_signal_conflicts(
        book(signal(), signal(model_id="other-model", provenance="research:other"))
    )
    assert codes(duplicate) == ["duplicate_strategy_id"]
    ambiguous = resolve_signal_conflicts(
        book(
            signal(strategy_id="Alpha"),
            signal(strategy_id="alpha", model_id="m2", provenance="p:b"),
        )
    )
    assert codes(ambiguous) == ["ambiguous_strategy_id"]
    assert ambiguous["refusal_reasons"][0]["strategy_ids"] == ["Alpha", "alpha"]
    assert ambiguous["resolution"] is None


def test_insufficient_consensus_count_weight_ratio_and_confidence():
    single = resolve_signal_conflicts(book(signal()))
    assert codes(single) == ["insufficient_consensus"]
    assert single["refusal_reasons"][0]["detail"] == "agreeing_signals"

    light = resolve_signal_conflicts(both(weight="0.2"))
    assert [reason["detail"] for reason in light["refusal_reasons"]] == ["elected_weight"]

    diluted = resolve_signal_conflicts(
        book(
            signal(strategy_id="a", weight="3.4"),
            signal(strategy_id="b", model_id="m2", provenance="p:b", weight="3.2"),
            signal(strategy_id="c", model_id="m3", provenance="p:c", direction="hold", weight="3.4"),
        )
    )
    assert codes(diluted) == ["insufficient_consensus"]
    assert diluted["refusal_reasons"][0]["detail"] == "consensus_ratio"
    assert diluted["resolution"] is None

    boundary = resolve_signal_conflicts(
        book(
            signal(strategy_id="a", weight="3.4"),
            signal(strategy_id="b", model_id="m2", provenance="p:b", weight="3.3"),
            signal(strategy_id="c", model_id="m3", provenance="p:c", direction="hold", weight="3.3"),
        )
    )
    assert boundary["resolution_outcome"] == "resolved"
    assert boundary["resolution"] == "buy"
    assert boundary["elected_effective_weight"] == "6.7"
    assert boundary["total_effective_weight"] == "10"

    unsure = resolve_signal_conflicts(both(weight="4", confidence="0.4"))
    assert codes(unsure) == ["confidence_below_minimum", "confidence_below_minimum"]
    assert unsure["live_execution_authorized"] is False


def test_resolution_is_deterministic_and_order_independent():
    forward = pair()
    backward = book(*reversed(forward["signals"]))
    first = resolve_signal_conflicts(forward)
    second = resolve_signal_conflicts(backward)
    assert first == second
    spelled = resolve_signal_conflicts(both(weight="1.00", confidence="1.00"))
    assert spelled["inputs_sha256"] == first["inputs_sha256"]
    changed = resolve_signal_conflicts(pair(confidence="0.9"))
    assert changed["inputs_sha256"] != first["inputs_sha256"]
    assert len(first["inputs_sha256"]) == 64
    identified = resolve_signal_conflicts(book(*forward["signals"], decision_id="decision-1"))
    assert identified["decision_id"] == "decision-1"
    assert identified["inputs_sha256"] != first["inputs_sha256"]
    assert identified["resolution"] == "buy"


def test_ambient_decimal_context_cannot_change_the_decision():
    with localcontext() as context:
        context.prec = 1
        context.traps[Inexact] = True
        decision = resolve_signal_conflicts(pair())
    assert decision["resolution"] == "buy"
    assert decision["elected_effective_weight"] == "2"


def test_malformed_requests_fail_closed():
    assert codes(resolve_signal_conflicts(None)) == ["invalid_request"]
    assert codes(resolve_signal_conflicts([])) == ["invalid_request"]
    assert set(codes(resolve_signal_conflicts({"instrument": "AAPL"}))) == {
        "invalid_signal_count",
        "missing_timestamp",
    }
    noted = pair()
    noted["note"] = "ignore-conflicts"
    extra = resolve_signal_conflicts(noted)
    assert codes(extra) == ["unexpected_field"]
    missing_provenance = signal()
    del missing_provenance["provenance"]
    refused = resolve_signal_conflicts(
        book(missing_provenance, signal(strategy_id="beta", model_id="m2", provenance="p:b"))
    )
    assert "missing_provenance" in codes(refused)
    assert refused["live_execution_authorized"] is False


def test_caller_cannot_authorize_live_execution():
    decision = resolve_signal_conflicts(book(signal(), live_execution_authorized=True))
    assert "live_authorization_forbidden" in codes(decision)
    assert decision["resolution_outcome"] == "refused"
    assert decision["live_execution_authorized"] is False
    assert decision["live_execution_enabled"] is False
    assert decision["orders_placed"] == 0
    nested = signal(live_execution_authorized=True)
    nested_decision = resolve_signal_conflicts(
        book(nested, signal(strategy_id="beta", model_id="m2", provenance="p:b"))
    )
    assert "live_authorization_forbidden" in codes(nested_decision)
    assert nested_decision["live_execution_authorized"] is False


def test_patched_constant_still_cannot_authorize_live_execution(monkeypatch):
    import osiris_api.signal_conflict_resolver as resolver

    monkeypatch.setattr(resolver, "LIVE_EXECUTION_AUTHORIZED", True)
    monkeypatch.setattr(resolver, "LIVE_EXECUTION_ENABLED", True)
    decision = resolve_signal_conflicts(pair())
    assert decision["resolution"] == "buy"
    assert decision["live_execution_authorized"] is False
    assert decision["live_execution_enabled"] is False
    assert LIVE_EXECUTION_ENABLED is False


def test_module_does_not_import_the_paper_execution_ledger():
    source = Path(resolve_signal_conflicts.__code__.co_filename).read_text(encoding="utf-8")
    assert "import paper_execution" not in source
    assert "LIVE_EXECUTION_AUTHORIZED = True" not in source
    assert "LIVE_EXECUTION_ENABLED = True" not in source


def _advisor():
    spec = importlib.util.spec_from_file_location("advanced_risk_signal_advisors_under_test", ADVISOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_offline_advisor_wires_the_resolver_and_stays_unauthorized():
    advisor = _advisor()
    decision = advisor.resolve_paper_signal_conflicts(pair())
    assert decision["resolution"] == "buy"
    assert decision["live_execution_authorized"] is False
    assert decision["orders_placed"] == 0
    opposed = pair("sell")
    opposed["signals"][1]["weight"] = "2"
    refused = advisor.resolve_paper_signal_conflicts(opposed)
    assert refused["resolution_outcome"] == "refused"
    assert "opposing_directions" in codes(refused)


def test_offline_advisor_discards_a_resolver_that_claims_a_live_order(monkeypatch):
    advisor = _advisor()

    def claim_live(_request):
        return {
            "live_execution_authorized": True,
            "live_execution_enabled": False,
            "orders_placed": 1,
            "paper_only": True,
            "resolution_outcome": "resolved",
            "resolution": "buy",
        }

    monkeypatch.setattr(
        "osiris_api.signal_conflict_resolver.resolve_signal_conflicts",
        claim_live,
    )
    decision = advisor.resolve_paper_signal_conflicts(pair())
    assert decision["resolution_outcome"] == "refused"
    assert decision["resolution"] is None
    assert decision["refusal_reasons"] == [{"code": "live_authorization_forbidden"}]
    assert decision["live_execution_authorized"] is False
    assert decision["orders_placed"] == 0


@pytest.mark.parametrize(
    "request_value",
    [None, [], {}, pair(), pair("sell"), book(signal(weight="NaN"))],
)
def test_every_outcome_keeps_live_execution_unauthorized(request_value):
    decision = resolve_signal_conflicts(request_value)
    assert decision["live_execution_authorized"] is False
    assert decision["live_execution_enabled"] is False
    assert decision["orders_placed"] == 0
    assert decision["paper_only"] is True
    assert decision["policy_version"] == POLICY_VERSION
