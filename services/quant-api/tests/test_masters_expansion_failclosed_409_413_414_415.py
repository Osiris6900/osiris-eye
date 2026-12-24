"""Team F masters/expansion fail-closed regressions (#409 #413 #414 #415).

Paper-only: nothing here authorizes live trading, routing, entitlements,
or marketplace/billing. Each test pins a previously fail-open primitive.
"""
import pytest

from osiris_api.advanced_systems import (
    attribution, compute_plan, incident_assessment, model_governance,
    monte_carlo, news_audit, order_book, regime_change, security_audit,
    strategy_discovery,
)
from osiris_api.institutional_modules import (
    alternative_data_intake, cross_market_correlation, options_surface_audit,
    portfolio_risk,
)


def test_alt_data_lookahead_and_garbage_timestamps_not_provenance():
    out = alternative_data_intake([
        {"source": "x", "event_time": "2026-01-02T00:00:00Z",
         "available_at": "2026-01-01T00:00:00Z"},          # lookahead
        {"source": 1, "event_time": "junk", "available_at": "junk"},
        {"source": "y", "event_time": "2026-01-01T00:00:00",  # naive tz
         "available_at": "2026-01-01T01:00:00"},
        {"source": "z", "event_time": "2026-01-01T00:00:00Z",
         "available_at": "2026-01-01T01:00:00Z"},          # valid PIT
        {"source": "z", "event_time": "2026-01-01T00:00:00Z",
         "available_at": "2026-01-01T01:00:00Z"},          # duplicate
    ], [0.01, 0.02])
    assert out["events_with_provenance"] == 1
    codes = [i["code"] for i in out["issues"]]
    assert codes == ["available_before_event", "missing_provenance",
                     "invalid_timestamp", "duplicate_event"]
    assert out["entitlements_verified"] is False and out["licensed"] is False


def test_options_duplicate_not_counted_valid_and_bool_rejected():
    p = {"strike": 100, "days_to_expiry": 30, "implied_volatility": 0.2}
    out = options_surface_audit([p, p, p])
    assert out["valid_points"] == 1 and len(out["issues"]) == 2
    bad = options_surface_audit([{"strike": True, "days_to_expiry": 30,
                                  "implied_volatility": 0.2}])
    assert bad["valid_points"] == 0


@pytest.mark.parametrize("fn,args", [
    (portfolio_risk, ({"a": [True, 0.01], "b": ["0.02", 0.01]},)),
    (cross_market_correlation, ({"a": [True, 0.01], "b": [0.02, 0.01]},)),
    (attribution, ({"a": [0.01], "b": [0.02]}, {"a": True, "b": 0})),
    (compute_plan, (1.9, True)),
    (compute_plan, ("10", "2")),
    (monte_carlo, (0, 0.01, 10 ** 9, 10)),
    (monte_carlo, (0, 0.01, 100, 100000)),
    (strategy_discovery, ([], [0.01, 0.02, 0.03])),
    (incident_assessment, ([{"status": "down"}],)),
    (incident_assessment, ([{"component": "a", "status": "down", "critical": "no"}],)),
    (order_book, ([{"price": 99, "quantity": 0}], [{"price": 101, "quantity": 1}])),
])
def test_bool_str_and_unbounded_inputs_rejected(fn, args):
    with pytest.raises(ValueError):
        fn(*args)


def test_zero_variance_baseline_shift_is_unbounded_not_small():
    gov = model_governance([5, 5, 5], [5.001, 5.001], threshold=1)
    assert gov["normalized_mean_shift"] is None
    assert gov["status"] == "review_required"
    assert gov["deployment_authorized"] is False
    same = model_governance([5, 5], [5, 5])
    assert same["normalized_mean_shift"] == 0.0
    reg = regime_change([5] * 20 + [5.001] * 20, window=20, threshold=2)
    assert reg["shift_z"] is None and reg["change_flag"] is True
    strat = strategy_discovery([[1, 1, 1, 1]], [0.01] * 4)
    assert strat["candidates"][0]["period_sharpe"] is None


def test_news_audit_timestamps_duplicates_and_bool_sentiment():
    out = news_audit([
        {"source": "s", "published_at": "junk", "event_time": "junk",
         "headline": "h", "sentiment": True},
        {"source": "s", "published_at": "2026-01-01T00:00:00Z",
         "event_time": "2026-01-02T00:00:00Z", "headline": "h2"},
        {"source": "s", "published_at": "2026-01-01T00:00:00Z",
         "event_time": "2026-01-02T00:00:00Z", "headline": "h2"},
    ])
    codes = [i["code"] for i in out["issues"]]
    assert "invalid_timestamp" in codes and "invalid_sentiment" in codes
    assert "published_before_event" in codes and "duplicate_item" in codes
    assert out["entitlements_verified"] is False


def test_security_audit_unhashable_grants_reported_not_crash():
    out = security_audit([{"role": "x", "permissions": [["read_research"]]}])
    assert out["status"] == "review_required"
    assert out["issues"][0]["code"] == "invalid_permissions"
    dup = security_audit([{"role": "a", "permissions": ["read_research"]},
                          {"role": "a", "permissions": ["approve_release"]}])
    assert "duplicate_role" in [i["code"] for i in dup["issues"]]
