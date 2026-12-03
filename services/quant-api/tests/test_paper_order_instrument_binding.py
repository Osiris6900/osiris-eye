"""A working paper order must keep the instrument identity approved at submission."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from osiris_api import paper_execution as ledger
from osiris_api.instrument_master import InstrumentMasterStore, instrument_db_path
from osiris_api.main import app
from osiris_api.risk import RiskLimits

NOW = "2026-11-23T15:00:00+00:00"
FRESH = "2026-11-23T14:59:30+00:00"
LATER = "2026-11-25T00:00:00+00:00"
LATER_FRESH = "2026-11-24T23:59:30+00:00"


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    ledger.initialize_paper_account("100000", RiskLimits(
        max_order_notional=100_000, max_position_notional=100_000,
        max_daily_loss=100_000, max_gross_exposure=100_000,
    ))
    return InstrumentMasterStore(instrument_db_path())


def _order():
    result = ledger.submit_paper_order(
        client_order_id="working", symbol="BTC", side="BUY", quantity="2", price="100",
        fee="0", observed_at=FRESH, now=NOW, risk_service_available=True,
        kill_switch_active=False, working=True,
    )
    assert result["state"] == "accepted"
    return result


def _fill(fill_id, *, later=True):
    return ledger.apply_paper_fill(
        client_order_id="working", client_fill_id=fill_id, quantity="1", price="100",
        observed_at=LATER_FRESH if later else FRESH, now=LATER if later else NOW,
    )


def _relist(store):
    original = store.get("crypto:PAPER:BTC", as_of=NOW)["instrument"]
    store.put(
        dict(original, effective_to=LATER), effective_at="2026-11-24T00:00:00+00:00",
    )
    store.put(dict(original, venue="OTHER", exchange="OTHER"), effective_at=LATER)
    assert store.assess("BTC", as_of=LATER)["instrument_id"] == "crypto:OTHER:BTC"


def _assert_economics_unchanged(before, after):
    for field in (
        "cash", "initial_cash", "realized_pnl", "unrealized_pnl", "fill_count", "order_count",
        "positions", "marks", "recent_fills", "orders", "open_orders",
    ):
        assert after[field] == before[field], field


def _assert_refusal(before, reason):
    after = ledger.snapshot()
    _assert_economics_unchanged(before, after)
    assert after["audit"][:-1] == before["audit"]
    refusal = after["audit"][-1]
    assert refusal["event"] == "fill_rejected"
    assert refusal["client_order_id"] == "working"
    assert json.loads(refusal["payload"])["reason"] == reason
    assert ledger.reconcile()["passed"] is True


@pytest.mark.parametrize("partial", [False, True], ids=["first-fill", "remaining-fill"])
@pytest.mark.parametrize("via_http", [False, True], ids=["library", "http"])
def test_relisted_symbol_cannot_fill_an_order_for_the_original_instrument(book, partial, via_http):
    _order()
    if partial:
        assert _fill("original-fill", later=False)["state"] == "partially_filled"
    _relist(book)
    before = ledger.snapshot()

    if via_http:
        response = TestClient(app).post("/paper/execution/orders/working/fills", json={
            "client_fill_id": "relisted-fill", "quantity": "1", "price": "100",
            "observed_at": LATER_FRESH, "now": LATER,
        })
        assert response.status_code == 422
        assert response.json()["detail"] == "instrument_identity_changed"
    else:
        with pytest.raises(ValueError, match="^instrument_identity_changed$"):
            _fill("relisted-fill")

    _assert_refusal(before, "instrument_identity_changed")


def test_same_instrument_with_a_new_metadata_version_can_still_fill(book):
    _order()
    original = book.get("crypto:PAPER:BTC", as_of=NOW)["instrument"]
    replacement = book.put(
        dict(original, tick_size="0.05", price_precision=2), effective_at=LATER,
    )["instrument"]
    assert original["content_hash"] != replacement["content_hash"]

    result = _fill("updated-metadata-fill")

    assert result["state"] == "partially_filled"
    current = ledger.snapshot()
    fill_event = next(row for row in reversed(current["audit"]) if row["event"] == "fill_recorded")
    payload = json.loads(fill_event["payload"])
    assert payload["instrument_id"] == "crypto:PAPER:BTC"
    assert payload["instrument_version"] == replacement["content_hash"]
    assert current["cash"] == "99900"
    assert ledger.reconcile()["passed"] is True


def test_existing_fill_replay_survives_a_later_symbol_relisting(book):
    _order()
    first = _fill("original-fill", later=False)
    _relist(book)
    before = ledger.snapshot()

    replay = _fill("original-fill")

    assert replay["status"] == "idempotent_replay"
    assert replay["fill"] == first["fill"]
    assert replay["risk_decision_id"] == first["risk_decision_id"]
    after = ledger.snapshot()
    _assert_economics_unchanged(before, after)
    assert after["audit"][:-1] == before["audit"]
    assert after["audit"][-1]["event"] == "idempotent_replay"
    assert ledger.reconcile()["passed"] is True


@pytest.mark.parametrize("partial", [False, True], ids=["unfilled", "partial"])
def test_legacy_order_without_instrument_binding_refuses_new_fills_but_can_cancel(book, monkeypatch, partial):
    # Recreate a genuine older journal contract without modifying its hashes or projections.
    with monkeypatch.context() as legacy:
        legacy.setattr(ledger, "_instrument_audit_fields", lambda _decision: {})
        legacy.setattr(ledger, "_fill_instrument_binding_reason", lambda *_args: None, raising=False)
        _order()
        if partial:
            first = _fill("legacy-fill", later=False)
    if partial:
        replay = _fill("legacy-fill")
        assert replay["status"] == "idempotent_replay"
        assert replay["fill"] == first["fill"]
    before = ledger.snapshot()

    with pytest.raises(ValueError, match="^instrument_binding_missing$"):
        _fill("new-fill")

    _assert_refusal(before, "instrument_binding_missing")
    assert ledger.cancel_paper_order(client_order_id="working")["state"] == "cancelled"
    assert ledger.reconcile()["passed"] is True
