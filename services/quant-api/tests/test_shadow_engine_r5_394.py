"""#394 regression: reseal resistance, daily halt, finite/type-strict fills."""

import hashlib
from decimal import Decimal

import pytest

from osiris_api.control_plane.database import Database, canonical, digest
from osiris_api.control_plane.shadow import COMPARISONS, RUNS, ShadowService
from osiris_api.prod_services.shadow_service import shadow_with_book
from osiris_api.research_lab.shadow import shadow_fill

TICKS = [
    {"event_ms": 10, "price": "100", "target": 1},
    {"event_ms": 20, "price": "100", "target": 1},
    {"event_ms": 30, "price": "110", "target": 0},
    {"event_ms": 40, "price": "110", "target": 0},
]


@pytest.fixture
def shadow(tmp_path):
    db = Database(str(tmp_path / "shadow.db"))
    return db, ShadowService(db)


def _reseal(db, collection, key, mutate, hash_field):
    item = db.get(collection, key)["value"]
    body = {k: v for k, v in item.items() if k != hash_field}
    mutate(body)
    body[hash_field] = digest(body)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE cp_documents SET body=? WHERE collection=? AND id=?",
            (canonical(body).decode(), collection, key),
        )


def test_resealed_run_with_negative_equity_or_garbage_fills_rejected(shadow):
    db, service = shadow
    service.run("r1", TICKS)

    def corrupt(body):
        body["equity"] = ["10000", "-5", "-5", "-5"]
        body["final_equity"] = "-5"
        body["pnl"] = "-10005"
        body["fills"] = [{"x": 1}]
        body["cash"] = "999999"

    _reseal(db, RUNS, "r1", corrupt, "shadow_run_sha256")
    with pytest.raises(ValueError, match="invalid_shadow_run"):
        service.get_run("r1")


def test_resealed_run_with_injected_authorization_rejected(shadow):
    db, service = shadow
    result = service.run("r2", TICKS)
    assert result["live_trading_authorized"] is False
    _reseal(db, RUNS, "r2", lambda b: b.update(live_trading_authorized=True),
            "shadow_run_sha256")
    with pytest.raises(ValueError, match="invalid_shadow_run"):
        service.get_run("r2")
    _reseal(db, RUNS, "r2", lambda b: b.update(extra="x"), "shadow_run_sha256")
    with pytest.raises(ValueError, match="invalid_shadow_run"):
        service.get_run("r2")


def test_resealed_comparison_rows_must_match_sealed_run(shadow):
    db, service = shadow
    run = service.run("r3", TICKS)
    observations = [
        {
            "event_ms": ms,
            "available_ms": ms + 1,
            "equity": equity,
            "source_sha256": hashlib.sha256(f"p:{ms}".encode()).hexdigest(),
        }
        for ms, equity in zip(run["event_times_ms"], run["equity"])
    ]
    created = service.create_comparison(
        "c3", "analyst",
        {"run_id": "r3", "comparison_as_of_ms": 100,
         "paper_observations": observations},
    )
    assert created["comparison"]["live_trading_authorized"] is False

    def fabricate(body):
        # Internally consistent but not the run's equity.
        body["rows"][1]["shadow_equity"] = "12345"
        body["rows"][1]["difference"] = str(
            Decimal("12345") - Decimal(body["rows"][1]["paper_equity"]))
        body["max_absolute_difference"] = body["rows"][1]["difference"]

    _reseal(db, COMPARISONS, "c3", fabricate, "comparison_sha256")
    with pytest.raises(ValueError, match="shadow_comparison_run_mismatch"):
        service.get_comparison("c3")


def test_daily_loss_halt_is_per_utc_day_not_cumulative(shadow):
    _, service = shadow
    day = 86_400_000
    ticks = [
        {"event_ms": 0, "price": "100", "target": 1},
        {"event_ms": 10, "price": "100", "target": 1},       # buys
        {"event_ms": 20, "price": "1", "target": 1},         # halt + liquidate
        {"event_ms": day, "price": "100", "target": 1},      # next UTC day
        {"event_ms": day + 10, "price": "100", "target": 1},  # re-enters
        {"event_ms": day + 20, "price": "100", "target": 1},
    ]
    result = service.run("r4", ticks, daily_loss_limit="10")
    assert result["risk_halted"] is True
    assert Decimal(result["quantity"]) > 0  # not halted forever
    # lagged target from prior day re-enters on first tick of new day
    assert result["fills"][-1]["event_ms"] == day
    assert result["broker_orders"] == 0
    assert result["live_trading_authorized"] is False


def test_legacy_compare_reports_non_executing(shadow):
    _, service = shadow
    run = service.run("r5", TICKS)
    comparison = service.compare("r5", run["equity"])
    assert comparison["live_execution"] is False
    assert comparison["live_trading_authorized"] is False


def test_shadow_primitives_reject_overflow_and_lax_types():
    with pytest.raises(ValueError):
        shadow_fill("buy", 1e308, 100)  # inf notional/fee
    with pytest.raises(ValueError):
        shadow_fill("buy", 1, 100, commission_bps=10001)
    with pytest.raises(ValueError):
        shadow_with_book("buy", 1e308, {"asks": [101], "bids": [100]})
    with pytest.raises(ValueError):
        shadow_with_book("buy", "5", {"asks": [101], "bids": [100]})
    with pytest.raises(ValueError):
        shadow_with_book("buy", None, {"asks": [101], "bids": [100]})
    with pytest.raises(ValueError):
        shadow_with_book("buy", 1, {"asks": ["101"], "bids": [100]})
    with pytest.raises(ValueError):
        shadow_with_book("buy", 1, {"asks": [101] * 10001, "bids": [100]})
    ok = shadow_with_book("buy", 1, {"asks": [101], "bids": [100]})
    assert ok["routed"] is False and ok["live_trading_authorized"] is False
