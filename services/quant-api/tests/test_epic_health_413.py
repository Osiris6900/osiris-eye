"""#413 observability: unknown is not healthy; SLO burn-rate alerts."""
import pytest

from osiris_api.research_lab import health


def _check(name, status="ok", age=1.0, max_age=30.0):
    return {"name": name, "status": status, "age_seconds": age,
            "max_age_seconds": max_age}


def test_all_fresh_ok_is_healthy():
    out = health.evaluate_health([_check("feed"), _check("risk")])
    assert out["overall"] == "healthy" and out["healthy"]
    assert out["live_trading_authorized"] is False


def test_unknown_stale_and_down_are_never_healthy():
    assert health.evaluate_health([])["overall"] == "unknown"
    assert health.evaluate_health(
        [_check("feed", "unknown")])["overall"] == "unknown"
    stale = health.evaluate_health([_check("feed", "ok", age=3600.0)])
    assert stale["overall"] == "unhealthy"
    assert stale["checks"][0]["reason"] == "stale_or_undated"
    assert health.evaluate_health(
        [_check("feed", "down")])["overall"] == "unhealthy"
    assert health.evaluate_health(
        [_check("feed", "degraded")])["overall"] == "degraded"
    # One bad check poisons the rollup even beside healthy ones.
    mixed = health.evaluate_health([_check("a"), _check("b", "banana")])
    assert mixed["overall"] == "unknown" and not mixed["healthy"]


def test_slo_burn_rate():
    ok = health.slo_burn_rate(9995, 10000, 0.999)
    assert ok["verdict"] == "ok" and ok["burn_rate"] == pytest.approx(0.5)
    burning = health.slo_burn_rate(9900, 10000, 0.999)
    assert burning["alert"] and burning["burn_rate"] == pytest.approx(10.0)
    no_data = health.slo_burn_rate(0, 0, 0.999)
    assert no_data["verdict"] == "unknown" and no_data["alert"]
    with pytest.raises(ValueError):
        health.slo_burn_rate(10, 5, 0.999)
    with pytest.raises(ValueError):
        health.slo_burn_rate(5, 10, 1.0)
