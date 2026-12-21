"""#396 liquidity intelligence: stored-book trust, stale cap, strict inputs.

Paper/research only; no live execution is authorized by any of this.
"""
import copy
from fractions import Fraction

import pytest

from osiris_api.control_plane.database import Database, canonical
from osiris_api.control_plane.depth import MAX_DEPTH_AGE_MS, DepthService
from osiris_api.phase7_market_intelligence import liquidity_forecast
from osiris_api.research_lab import liquidity


class _Transport:
    def request(self, method, url):
        return {
            "sequence": 7,
            "bids": [["100", "2", 1], ["99", "1", 2]],
            "asks": [["101", "1", 1], ["102", "3", 2]],
        }


@pytest.fixture
def depth(tmp_path):
    db = Database(str(tmp_path / "depth.db"))
    now = [100.0]
    service = DepthService(
        db, entitlement_reference="fixture-only",
        transport=_Transport(), clock=lambda: now[0],
    )
    return service, db, now


def test_impact_captures_spread_and_retained_depth(depth):
    service, _, _ = depth
    service.capture("BTC-USD")
    out = service.impact("BTC-USD", "buy", "0.5")
    assert out["best_bid"] == "100" and out["best_ask"] == "101"
    assert out["spread"] == "1"
    ratio = out["spread_bps_exact_ratio"]
    assert Fraction(int(ratio["numerator"]), int(ratio["denominator"])) == \
        Fraction(1) / Fraction(201, 2) * 10_000
    assert out["retained_bid_levels"] == 2
    assert out["retained_bid_quantity"] == "3"
    assert out["retained_bid_notional"] == "299"
    assert out["retained_ask_levels"] == 2
    assert out["retained_ask_quantity"] == "4"
    assert out["retained_ask_notional"] == "407"
    assert out["execution_authorized"] is False


def test_stale_gate_cannot_be_widened_past_ceiling(depth):
    service, _, now = depth
    service.capture("BTC-USD")
    now[0] += 86_400 * 365  # a year later
    with pytest.raises(ValueError):
        service.impact("BTC-USD", "buy", "0.5", max_age_ms=10**15)
    with pytest.raises(ValueError):
        service.current_snapshot("BTC-USD", max_age_ms=MAX_DEPTH_AGE_MS + 1)
    # Within the ceiling the gate still refuses the year-old book as stale.
    with pytest.raises(ValueError, match="stale_depth"):
        service.impact("BTC-USD", "buy", "0.5", max_age_ms=MAX_DEPTH_AGE_MS)


def _tamper(db, book, mutate):
    bad = copy.deepcopy(book)
    mutate(bad)
    body = canonical(bad).decode()
    with db.transaction() as conn:
        conn.execute("UPDATE cp_documents SET body=? WHERE collection='depth'", (body,))
        conn.execute(
            "UPDATE cp_documents SET body=? WHERE collection='depth-history'", (body,))


@pytest.mark.parametrize("mutate", [
    lambda b: b.update(bids=[]),
    lambda b: b.pop("entitlement_reference"),
    lambda b: b.update(captured_ms="100000"),
    lambda b: b.update(bids=[["102", "1"]]),                 # crossed
    lambda b: b.update(bids=[["99", "1"], ["100", "1"]]),    # unsorted
    lambda b: b.update(bids=[["100", "1"], ["100", "1"]]),   # duplicate
    lambda b: b.update(bids=[["100", "-1"]]),                # negative size
    lambda b: b.update(instrument="ETH-USD"),
    lambda b: b.update(venue="evil", source_url="https://evil.example/book"),
    lambda b: b.update(sequence="7"),
    lambda b: b.update(bids_truncated="yes"),
    lambda b: b.update(raw_sha256="not-a-hash"),
    lambda b: b.update(snapshot_id="book:forged"),
    lambda b: b.update(extra_field="smuggled"),
])
def test_tampered_stored_book_fails_closed(depth, mutate):
    service, db, _ = depth
    book = service.capture("BTC-USD")
    _tamper(db, book, mutate)
    with pytest.raises(ValueError, match="depth_snapshot_invalid"):
        service.impact("BTC-USD", "buy", "0.5")


def test_valid_stored_book_still_reads_after_revalidation(depth):
    service, _, _ = depth
    service.capture("BTC-USD")
    book, age = service.current_snapshot("BTC-USD")
    assert book["sequence"] == 7 and age == 0


@pytest.mark.parametrize("returns,volumes", [
    (["0.01"], [100.0]), ([None], [100.0]), ([10**400], [100.0]),
    ([1e308], [1e-308]),                       # result would be inf
    ((x for x in [0.01]), [100.0]),            # generator, no len()
    ([True], [100.0]), ([0.01], ["100"]),
])
def test_research_amihud_strict(returns, volumes):
    with pytest.raises(ValueError):
        liquidity.amihud(returns, volumes)


@pytest.mark.parametrize("levels", [
    [], ["5"], [None], [True], [1e308, 1e308], (x for x in [1.0, 2.0]),
])
def test_book_depth_no_data_and_strict(levels):
    with pytest.raises(ValueError):
        liquidity.book_depth(levels)


def test_book_depth_and_amihud_valid():
    assert liquidity.book_depth([1.5, 2.5]) == 4.0
    assert liquidity.amihud([0.02, -0.01], [100.0, 50.0]) == pytest.approx(0.0002)


@pytest.mark.parametrize("spread,volume,vol,horizon", [
    (["1", "2"], [10, 10], [0.1, 0.1], 1),
    ([True, 2], [10, 10], [0.1, 0.1], 1),
    ([1, 2], [10, 10], [0.1, 0.1], True),
    ([1, 2], [10, 10], [0.1, 0.1], 10**18),
    ([10, 10], [0, 0], [0.1, 0.1], 1),                    # zero volume no-data
    ([1e308, 1e308], [1e-308, 1e-308], [1e308, 1e308], 1),  # inf score
])
def test_liquidity_forecast_fails_closed(spread, volume, vol, horizon):
    with pytest.raises(ValueError):
        liquidity_forecast(spread, volume, vol, horizon=horizon)


def test_liquidity_forecast_valid_stays_uncalibrated():
    out = liquidity_forecast([2, 2, 3, 2], [100, 110, 90, 80], [0.1, 0.1, 0.2, 0.1])
    assert out["forecast_calibrated"] is False
    assert out["source_data_connected"] is False
