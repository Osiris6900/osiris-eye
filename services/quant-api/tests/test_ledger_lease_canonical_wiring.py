"""Canonical ledger lease wiring: every mutation path is fenced.

The main order/fill/cancel/mark paths already held the single-writer
authority lease. These tests pin the remaining canonical mutation entry
points -- pre-trade authorization (audit + reservation), day-order expiry,
broker-book reconciliation persistence, broker reservation sync, and
broker execution-evidence persistence -- so a foreign or stale writer
fails closed on each of them and changes nothing. Paper-only.
"""
from __future__ import annotations

import threading
from decimal import Decimal

import pytest

from osiris_api.paper_authority import paper_writer
from osiris_api.paper_broker_execution_store import (
    _persist_verified_execution_evidence,
)
from osiris_api.paper_broker_reservations import (
    broker_binding,
    synchronize_broker_reservation,
)
from osiris_api.paper_execution import (
    LIVE_EXECUTION_ENABLED,
    authorize_paper_submission,
    expire_paper_orders,
    initialize_paper_account,
    reconcile_broker_book,
    snapshot,
    submit_paper_order,
)
from osiris_api.risk import RiskLimits

NOW = "2026-11-22T15:00:00+00:00"
FRESH = "2026-11-22T14:59:30+00:00"
NEXT_DAY = "2026-11-23T15:00:00+00:00"
CLOCK = [1_700_000_000.0]
CONTROL_DB = "control-fixture.sqlite3"
ORDER = {
    "client_order_id": "broker-1", "symbol": "BTC", "side": "BUY",
    "quantity": "1", "limit_price": "100",
}
RESPONSE = {
    "id": "broker-order-1", "client_order_id": "broker-1",
    "status": "accepted", "symbol": "BTC", "side": "buy", "qty": "1",
    "limit_price": "100", "type": "limit", "time_in_force": "day",
    "filled_qty": "0", "filled_avg_price": None,
}


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_PAPER_WRITER_TOKEN", raising=False)
    monkeypatch.delenv("OSIRIS_PAPER_WRITER_INCARNATION", raising=False)
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    monkeypatch.delenv("OSIRIS_PAPER_BROKER_SNAPSHOT", raising=False)
    CLOCK[0] = 1_700_000_000.0
    with paper_writer("alpha", clock=lambda: CLOCK[0]):
        initialize_paper_account("100000", RiskLimits(
            max_order_notional=100_000, max_position_notional=100_000,
            max_daily_loss=100_000, max_gross_exposure=100_000,
        ))
        resting = submit_paper_order(
            client_order_id="resting-1", symbol="BTC", side="BUY",
            quantity="1", price="100", fee="0", observed_at=FRESH, now=NOW,
            risk_service_available=True, kill_switch_active=False,
            working=True,
        )
        assert resting["state"] == "accepted"
    return tmp_path


def _evidence_bundle():
    return {
        "schema": "osiris.paper-broker-execution-evidence.v1",
        "origin": "https://paper-api.alpaca.markets",
        "status": "complete", "fee_status": "unknown",
        "accounting_authorized": False, "live_execution": False,
        "control_version": 1, "retrieved_at": NOW,
        "client_order_id": ORDER["client_order_id"],
        "broker_order_id": RESPONSE["id"],
        "binding": broker_binding(CONTROL_DB, ORDER),
        "order": dict(ORDER),
        "before_snapshot": dict(RESPONSE),
        "after_snapshot": dict(RESPONSE),
        "activities": [], "raw_page_hashes": ["ab" * 32],
    }


def test_live_execution_stays_disabled():
    assert LIVE_EXECUTION_ENABLED is False


def test_foreign_writer_fenced_on_every_remaining_mutation_path(book):
    with paper_writer("alpha", clock=lambda: CLOCK[0]):
        synchronize_broker_reservation(
            broker_binding(CONTROL_DB, ORDER), ORDER, RESPONSE)
    before = snapshot()
    assert before["authority"]["epoch"] == 1

    with paper_writer("beta", clock=lambda: CLOCK[0]):
        # Pre-trade authorization fails closed: no approval, no audit row.
        decision = authorize_paper_submission(
            client_order_id="auth-1", symbol="BTC", side="BUY",
            quantity=Decimal(1), price=Decimal(100))
        assert decision["approved"] is False
        assert decision["audit_seq"] is None
        assert decision["live_execution"] is False
        # Day-order expiry cannot mutate under a foreign lease.
        with pytest.raises(ValueError, match="split_brain_rejected"):
            expire_paper_orders(now=NEXT_DAY)
        # Persisting a broker reconciliation run is fenced too.
        with pytest.raises(ValueError, match="split_brain_rejected"):
            reconcile_broker_book(now=NOW)
        # Broker reservation sync and evidence persistence likewise.
        with pytest.raises(ValueError, match="split_brain_rejected"):
            synchronize_broker_reservation(
                broker_binding(CONTROL_DB, ORDER), ORDER, RESPONSE)
        with pytest.raises(ValueError, match="split_brain_rejected"):
            _persist_verified_execution_evidence(CONTROL_DB, _evidence_bundle())

    # Nothing changed, including the lease itself (rollbacks, no renewal).
    assert snapshot() == before

    # The lease holder still works on every one of those paths.
    with paper_writer("alpha", clock=lambda: CLOCK[0]):
        decision = authorize_paper_submission(
            client_order_id="auth-1", symbol="BTC", side="BUY",
            quantity=Decimal(1), price=Decimal(100))
        assert decision["audit_seq"] is not None
        receipt = _persist_verified_execution_evidence(
            CONTROL_DB, _evidence_bundle())
        assert receipt["status"] == "evidence_recorded"
        assert receipt["live_execution"] is False
        # Idempotent replays write nothing, not even a lease renewal.
        settled = snapshot()
        assert _persist_verified_execution_evidence(
            CONTROL_DB, _evidence_bundle())["replayed"] is True
        synchronize_broker_reservation(
            broker_binding(CONTROL_DB, ORDER), ORDER, RESPONSE)
        assert snapshot() == settled
        expired = expire_paper_orders(now=NEXT_DAY)
        assert expired["expired"] == ["resting-1"]
        settled = snapshot()
        assert expire_paper_orders(now=NEXT_DAY)["expired"] == []
        assert snapshot() == settled
        # Last: an unreconciled broker run halts later risk-increasing
        # paths by design, so it must not precede the expiry above.
        report = reconcile_broker_book(now=NOW)
        assert report["live_execution"] is False
    assert snapshot()["authority"]["epoch"] == 1


def test_crash_rollback_then_expiry_takeover_fences_stale_writer(book):
    # Alpha's lease lapses (crash: no renewal). Beta's first expiry attempt
    # crashes before commit: order and lease roll back together, epoch 1.
    CLOCK[0] += 31
    with paper_writer("beta", clock=lambda: CLOCK[0]), pytest.raises(
            RuntimeError, match="simulated_crash"):
        expire_paper_orders(now=NEXT_DAY, simulate_crash=True)
    view = snapshot()
    assert view["authority"]["epoch"] == 1
    assert [o["client_order_id"] for o in view["open_orders"]] == ["resting-1"]

    # Recovery: beta takes the next epoch and the mutation commits.
    with paper_writer("beta", clock=lambda: CLOCK[0]):
        assert expire_paper_orders(now=NEXT_DAY)["expired"] == ["resting-1"]
    assert snapshot()["authority"]["epoch"] == 2

    # The stale writer is now fenced on the newly wired paths as well.
    with paper_writer("alpha", clock=lambda: CLOCK[0]):
        with pytest.raises(ValueError, match="split_brain_rejected"):
            expire_paper_orders(now=NEXT_DAY)
        decision = authorize_paper_submission(
            client_order_id="auth-stale", symbol="BTC", side="BUY",
            quantity=Decimal(1), price=Decimal(100))
        assert decision["approved"] is False
        assert decision["audit_seq"] is None
    assert snapshot()["authority"]["epoch"] == 2


def test_concurrent_takeover_exactly_one_writer_wins(book):
    CLOCK[0] += 31  # alpha crashed; lease expired
    barrier = threading.Barrier(8)
    wins, losses = [], []

    def contend(index):
        barrier.wait(timeout=10)
        try:
            with paper_writer(f"writer-{index}", clock=lambda: CLOCK[0]):
                wins.append(expire_paper_orders(now=NEXT_DAY))
        except ValueError as exc:
            losses.append(str(exc))

    threads = [threading.Thread(target=contend, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(wins) == 1
    assert wins[0]["expired"] == ["resting-1"]
    assert losses == ["split_brain_rejected"] * 7
    assert snapshot()["authority"]["epoch"] == 2
