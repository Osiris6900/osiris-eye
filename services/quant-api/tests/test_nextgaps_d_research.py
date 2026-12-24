"""Next-gaps slice D: huge-int crash, marketplace laundering, calendar bound.

A huge JSON int (10**400) must be invalid input with a fail-closed
verdict, never an OverflowError traceback; payment fields and
self-review cannot be laundered by casing; holiday materialisation
is bounded. PAPER-ONLY throughout.
"""
from datetime import date

import pytest

from osiris_api.research_lab import (
    adversarial, backtest_integrity, calendar, causal, derivatives,
    distributed_training, epic412, expansion_next, federated,
    hardware_parity, institutional, invariants, marketplace,
    network_convergence, platform414, research_agent,
)

HUGE = 10 ** 400


def test_huge_int_helpers_fail_closed_not_crash():
    assert backtest_integrity._finite_nonnegative(HUGE) is False
    assert distributed_training._nonnegative_number(HUGE) is False
    assert epic412._num(HUGE) is False
    assert expansion_next._num(HUGE) is False
    assert institutional._num(HUGE) is False
    assert invariants._finite(HUGE) is False
    assert research_agent._positive_number(HUGE) is False


def test_huge_int_public_primitives_fail_closed():
    with pytest.raises(ValueError):
        adversarial.generate("crash", base_price=HUGE, ticks=4, seed=1)
    with pytest.raises(ValueError):
        derivatives.price_and_greeks(HUGE, 100, 1, 0.0, 0.2)
    with pytest.raises(ValueError):
        hardware_parity.reference_ewma([1.0, HUGE], 0.5)
    with pytest.raises(ValueError):
        platform414._num("x", HUGE)
    result = federated.aggregate(
        [{"participant": "a", "vector": [HUGE]}], {"a"})
    assert result["pass"] is False
    assert network_convergence._finite(HUGE) is False
    with pytest.raises(ValueError):
        causal._sample("treated", [HUGE])


def _listing(**extra):
    listing = {
        "provenance": {"author_id": "a", "strategy_id": "s",
                       "version": "1", "lineage_head_hash": "a" * 64,
                       "backtest_fingerprint": "b" * 64},
        "disclosure": {"risks": "r", "limitations": "l",
                       "data_sources": "d", "paper_only": True},
    }
    listing.update(extra)
    return listing


def test_marketplace_payment_key_case_laundering_denied():
    for extra in ({"Price": 99}, {"nested": {"PAYMENT": "x"}},
                  {"items": [{" Checkout ": "y"}]}):
        result = marketplace.validate_listing(_listing(**extra))
        assert result["pass"] is False
        assert result["reason"] == "payments_out_of_scope"


def test_marketplace_deep_listing_fails_closed_not_recursion():
    deep, cursor = {}, None
    cursor = deep
    for _ in range(2000):
        cursor["x"] = {}
        cursor = cursor["x"]
    result = marketplace.validate_listing(deep)
    assert result["pass"] is False
    assert result["reason"] == "listing_too_deep_or_large"


def test_marketplace_self_review_case_laundering_denied():
    checklist = {k: True for k in marketplace.REVIEW_CHECKLIST}
    result = marketplace.review_transition(
        "in_review", "approve", author_id="Alice", reviewer_id="alice",
        checklist=checklist)
    assert result["pass"] is False
    assert result["reason"] == "author_cannot_review_own_listing"
    result = marketplace.review_transition(
        "in_review", "approve", author_id=None, reviewer_id="bob",
        checklist=checklist)
    assert result["pass"] is False
    assert result["reason"] == "author_required"


def test_marketplace_banned_phrase_spacing_laundering_denied():
    result = marketplace.validate_listing(
        _listing(summary="guaranteed   return for everyone"))
    assert result["pass"] is False
    assert result["reason"] == "guaranteed_return_language_refused"


def test_calendar_holidays_bounded():
    with pytest.raises(ValueError):
        calendar.is_open(date(2026, 1, 5),
                         iter(lambda: date(2026, 1, 1), None))
    assert calendar.is_open(date(2026, 1, 5), {date(2026, 1, 1)}) is True
