"""A depth plan cannot reinterpret an open order as a later same-symbol listing."""
from datetime import UTC, datetime

import pytest

from osiris_api import paper_execution as ledger
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.depth import DepthService
from osiris_api.instrument_master import InstrumentMasterStore, instrument_db_path
from osiris_api.paper_authority import paper_writer
from osiris_api.paper_depth_execution import execute_depth_fill

START = datetime(2026, 11, 13, 21, 30, tzinfo=UTC).timestamp()
SWITCH = START + 1
ORIGINAL_ID = "crypto:PAPER:BTC-USD"


def _iso(stamp):
    return datetime.fromtimestamp(stamp, UTC).isoformat()


class FixtureTransport:
    sequence = 1

    def request(self, method, url):
        assert method == "GET"
        assert url == "https://api.exchange.coinbase.com/products/BTC-USD/book?level=2"
        return {
            "sequence": self.sequence,
            "asks": [["101", "10", 1], ["102", "20", 1]],
            "bids": [["99", "10", 1], ["98", "10", 1]],
        }


@pytest.fixture
def depth_book(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    clock, transport = [START], FixtureTransport()
    service = DepthService(
        Database(str(tmp_path / "control.sqlite3")),
        entitlement_reference="synthetic-depth-identity-fixture-only",
        transport=transport, clock=lambda: clock[0],
    )
    # Keep the unrelated writer lease deterministic so complete snapshots can
    # prove that refusals and committed-plan replays preserve the entire book.
    with paper_writer("depth-identity-fixture", clock=lambda: START):
        ledger.initialize_paper_account("10000")
        service.capture("BTC-USD")
        clock[0] += 0.5
        yield service, clock, transport


def _order(clock, *, executable):
    result = ledger.submit_paper_order(
        client_order_id="resting", symbol="BTC-USD", side="BUY", quantity="3",
        price="102" if executable else "100", fee="0",
        observed_at=_iso(clock[0]), now=_iso(clock[0]),
        risk_service_available=True, kill_switch_active=False, working=True,
    )
    assert result["state"] == "accepted"
    assert result["instrument_id"] == ORIGINAL_ID
    return result


def _relist():
    store = InstrumentMasterStore(instrument_db_path())
    original = store.get(ORIGINAL_ID, as_of=_iso(START))["instrument"]
    store.put(
        {**original, "effective_to": _iso(SWITCH)}, effective_at=_iso(START - 86400),
    )
    store.put({**original, "venue": "OTHER", "exchange": "OTHER"}, effective_at=_iso(SWITCH))
    return store


def _execute(service, plan_id="new-plan"):
    return execute_depth_fill(
        service, client_order_id="resting", client_plan_id=plan_id,
        risk_service_available=True,
    )


@pytest.mark.parametrize("executable", [True, False], ids=["selected-fill", "no-liquidity"])
def test_relisted_depth_plan_refuses_before_any_paper_book_write(depth_book, executable):
    service, clock, transport = depth_book
    _order(clock, executable=executable)
    _relist()
    clock[0] = SWITCH + 1
    transport.sequence = 2
    service.capture("BTC-USD")
    clock[0] += 0.5
    before = ledger.snapshot()

    with pytest.raises(ValueError, match="^instrument_identity_changed$"):
        _execute(service)

    assert ledger.snapshot() == before
    assert before["marks"] == []
    assert before["fill_count"] == 0
    assert ledger.reconcile()["passed"] is True


@pytest.mark.parametrize("executable", [True, False], ids=["selected-fill", "no-liquidity"])
def test_capture_before_relisting_cannot_authorize_a_decision_after_it(depth_book, executable):
    service, clock, _ = depth_book
    _order(clock, executable=executable)
    _relist()
    # The original capture remains fresh and resolves to PAPER at capture time.
    # The decision occurs after the symbol has moved to OTHER.
    clock[0] = SWITCH + 0.5
    before = ledger.snapshot()

    with pytest.raises(ValueError, match="^instrument_identity_changed$"):
        _execute(service)

    assert ledger.snapshot() == before
    assert ledger.reconcile()["passed"] is True


@pytest.mark.parametrize("executable", [True, False], ids=["selected-fill", "no-liquidity"])
def test_committed_depth_plan_replays_after_relisting_without_new_writes(depth_book, executable):
    service, clock, _ = depth_book
    _order(clock, executable=executable)
    first = _execute(service, "committed-plan")
    _relist()
    clock[0] = SWITCH + 10  # A replay does not need a fresh source snapshot.
    before = ledger.snapshot()

    replay = _execute(service, "committed-plan")

    assert replay["status"] == "idempotent_replay"
    assert replay["depth"] == first["depth"]
    assert replay["fill"] == first["fill"]
    assert ledger.snapshot() == before


def test_same_identity_metadata_update_still_permits_a_valid_depth_fill(depth_book):
    service, clock, transport = depth_book
    original = _order(clock, executable=True)
    store = InstrumentMasterStore(instrument_db_path())
    record = store.get(ORIGINAL_ID, as_of=_iso(START))["instrument"]
    updated = store.put(
        {**record, "tick_size": "0.01", "price_precision": 2},
        effective_at=_iso(SWITCH),
    )
    assert updated["instrument"]["content_hash"] != original["instrument_version"]
    clock[0] = SWITCH + 1
    transport.sequence = 2
    service.capture("BTC-USD")
    clock[0] += 0.5

    result = _execute(service)

    assert result["state"] == "partially_filled"
    assert result["fill"]["quantity"] == "1"
    assert result["fill"]["price"] == "101"
    assert ledger.reconcile()["passed"] is True


def test_relisting_during_final_fill_check_rolls_back_prepared_depth_writes(depth_book, monkeypatch):
    service, clock, _ = depth_book
    _order(clock, executable=True)
    clock[0] = SWITCH + 0.5
    before = ledger.snapshot()
    original_decision = ledger.instrument_decision
    calls = 0

    def relist_between_prepare_and_fill(*args, **kwargs):
        nonlocal calls
        calls += 1
        # The capture-time and decision-time checks both saw the original
        # catalog. Another writer publishes the replacement before the shared
        # fill path's independent check, after prepare has staged its mark.
        if calls == 3:
            _relist()
        return original_decision(*args, **kwargs)

    monkeypatch.setattr(ledger, "instrument_decision", relist_between_prepare_and_fill)

    with pytest.raises(ValueError, match="^instrument_identity_changed$"):
        _execute(service)

    assert calls == 3
    assert ledger.snapshot() == before
    assert ledger.reconcile()["passed"] is True
