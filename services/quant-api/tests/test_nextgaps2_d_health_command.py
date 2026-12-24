"""Slice D regressions: health/command identity splitting (paper-only)."""
import pytest

from osiris_api.research_lab import command, health


def _check(name, status="ok"):
    return {"name": name, "status": status,
            "age_seconds": 0, "max_age_seconds": 10}


def test_health_case_whitespace_duplicate_is_not_two_checks():
    result = health.evaluate_health([_check("api"), _check("API")])
    assert result["overall"] == "unhealthy"
    assert result["healthy"] is False
    result = health.evaluate_health([_check("api"), _check(" api\n")])
    assert result["healthy"] is False


def test_slo_fractional_counts_rejected():
    with pytest.raises(ValueError):
        health.slo_burn_rate(999.5, 1000, 0.999)
    with pytest.raises(ValueError):
        health.slo_burn_rate(True, 1000, 0.999)


def test_command_newline_status_is_not_healthy():
    for modules in ({"api": "ok\n"}, {"api\n": "ok"}, {" api": "ok"}):
        with pytest.raises(ValueError):
            command.snapshot(modules)
    assert command.snapshot({"api": "ok"})["overall_status"] == "healthy"
