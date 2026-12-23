"""Degraded host clock must fail closed on every order-moving path.

Submit already bound the real clock-health reading, but a working fill
bound ``clock_healthy=True`` outright and broker authorize bound
nothing (the context default is healthy). A degraded clock therefore
blocked new internal orders while still approving broker submissions
and executing resting fills, even though both measure mark freshness
on that same clock. PAPER-ONLY: nothing here authorizes live trading.
"""
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from osiris_api.control_plane.clock import install_clock_health, labelled_process_clock
from osiris_api.paper_execution import (
    apply_paper_fill,
    authorize_paper_submission,
    initialize_paper_account,
    mark_to_market,
    snapshot,
    submit_paper_order,
)

DEGRADED = {
    "status": "degraded", "reason": "sync_unknown", "clock_source_id": "unknown",
    "offset_ms": None, "uncertainty_ms": None, "orders_fail_closed": True,
    "live_trading_authorized": False, "network_probe": False,
}


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "exec.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    initialize_paper_account("100000")
    return tmp_path


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _authorize(key):
    return authorize_paper_submission(
        client_order_id=key, symbol="BTC", side="BUY",
        quantity=Decimal(1), price=Decimal(100))


def test_degraded_clock_blocks_broker_authorize_not_only_submit(db):
    stamp = _stamp()
    mark_to_market({"BTC": "100"}, observed_at=stamp, now=stamp)
    assert _authorize("healthy")["approved"] is True

    install_clock_health(DEGRADED)
    stamp = _stamp()
    mark_to_market({"BTC": "100"}, observed_at=stamp, now=stamp)
    decision = _authorize("degraded")
    assert decision["approved"] is False
    assert decision["reason"] == "clock_degraded"
    assert decision["limits_evaluated"] is False
    assert decision["inputs"]["clock_healthy"] is False
    assert decision["live_execution"] is False
    assert decision["broker_order_submitted"] is False
    assert snapshot()["fill_count"] == 0

    install_clock_health(labelled_process_clock(source_id="osiris.test-health"))
    stamp = _stamp()
    mark_to_market({"BTC": "100"}, observed_at=stamp, now=stamp)
    assert _authorize("recovered")["approved"] is True


def test_degraded_clock_blocks_resting_fill_until_recovery(db):
    stamp = _stamp()
    resting = submit_paper_order(
        client_order_id="working", symbol="BTC", side="BUY", quantity="1",
        price="100", observed_at=stamp, now=stamp, working=True)
    assert resting["status"] == "accepted"

    install_clock_health(DEGRADED)
    stamp = _stamp()
    with pytest.raises(ValueError, match="^clock_degraded$"):
        apply_paper_fill(client_order_id="working", client_fill_id="f1",
                         quantity="1", observed_at=stamp, now=stamp)
    book = snapshot()
    assert book["fill_count"] == 0
    assert book["cash"] == "100000"
    assert book["positions"] == []

    # The rejection is not terminal: the same fill executes once the
    # host clock is healthy again.
    install_clock_health(labelled_process_clock(source_id="osiris.test-health"))
    stamp = _stamp()
    filled = apply_paper_fill(client_order_id="working", client_fill_id="f1",
                              quantity="1", observed_at=stamp, now=stamp)
    assert filled["status"] == "filled"
    assert snapshot()["cash"] == "99900"
