"""Round-2 bug hunt: paper guard / RBAC truthiness and crash-on-deny."""
from decimal import Decimal

import pytest

from osiris_api.admin_centre import authorize
from osiris_api.paper_order_guard import Decision, PaperOrder, PaperOrderGuard


def _order(cid="o1"):
    return PaperOrder(cid, "AAA", Decimal(1), Decimal(10))


def test_set_paper_enabled_rejects_truthy_strings():
    guard = PaperOrderGuard(Decimal("1000"))
    with pytest.raises(ValueError):
        guard.set_paper_enabled("false")  # used to un-halt the guard
    assert guard.halted is True
    with pytest.raises(ValueError):
        guard.set_paper_enabled(1)
    assert guard.halted is True


def test_risk_approved_must_be_true_not_truthy():
    guard = PaperOrderGuard(Decimal("1000"))
    guard.set_paper_enabled(True)
    result = guard.evaluate(_order(), risk_approved="false")
    assert result.decision is Decision.REJECTED
    result = guard.evaluate(_order(), risk_approved=1)
    assert result.decision is Decision.REJECTED


def test_whitespace_client_order_id_is_same_order():
    guard = PaperOrderGuard(Decimal("1000"))
    guard.set_paper_enabled(True)
    assert guard.evaluate(_order("o1"), risk_approved=True).decision \
        is Decision.ACCEPTED
    # " o1" must not mint a second order under a whitespace variant.
    assert guard.evaluate(_order(" o1 "), risk_approved=True).decision \
        is Decision.REPLAY


def test_guard_rejects_non_decimal_amounts_without_crashing():
    with pytest.raises(ValueError):
        PaperOrderGuard(1000.0)
    guard = PaperOrderGuard(Decimal("1000"))
    guard.set_paper_enabled(True)
    bad = PaperOrder("o2", "AAA", 1.0, Decimal(10))
    assert guard.evaluate(bad, risk_approved=True).decision \
        is Decision.REJECTED


def test_authorize_denies_unhashable_role_and_action():
    assert authorize(["viewer"], "read_health", True) is False
    assert authorize("viewer", ["read_health"], True) is False
    assert authorize("viewer", "read_health", True) is True
    assert authorize("viewer", "read_health", "true") is False
