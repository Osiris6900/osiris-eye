"""Advanced-systems (9-20) overflow/coercion fail-closed regressions.

Paper-only diagnostics must never publish inf/nan, launder an extreme
spread/shift into a small safe-looking number, crash with OverflowError
on finite inputs, coerce non-string graph ids, or accept unbounded
collections. live_trading_authorized stays False everywhere it appears.
"""
import math

import pytest

from osiris_api.advanced_systems import (
    attribution,
    execution_sim,
    incident_assessment,
    knowledge_graph,
    model_governance,
    monte_carlo,
    news_audit,
    order_book,
    regime_change,
    security_audit,
    strategy_discovery,
)


def test_huge_int_is_value_error_not_overflow_crash():
    with pytest.raises(ValueError):
        monte_carlo(10 ** 400, 0)
    with pytest.raises(ValueError):
        execution_sim(10 ** 400, 100, [])
    with pytest.raises(ValueError):
        model_governance([10 ** 400, 1], [1, 2])


def test_extreme_baseline_shift_does_not_crash_or_fake_safe():
    # (x-m)**2 overflowed with OverflowError on finite inputs.
    gov = model_governance([-1e308, 1e308], [1e308, 1e308], threshold=1)
    assert gov["normalized_mean_shift"] == pytest.approx(1.0)
    assert gov["deployment_authorized"] is False
    reg = regime_change([-1e308, 1e308, 1e308, 1e308], window=2, threshold=2)
    assert reg["shift_z"] == pytest.approx(1.0)
    assert reg["change_flag"] is False
    strat = strategy_discovery([[1, 1, 1]], [0.01, 1e308, -0.5])
    cand = strat["candidates"][0]
    assert math.isfinite(cand["mean_return"])
    assert cand["period_sharpe"] is None or math.isfinite(cand["period_sharpe"])


def test_shift_overflow_is_unbounded_none_not_inf():
    gov = model_governance([0, 1e-308], [1.7e308, 1.7e308], threshold=1)
    assert gov["normalized_mean_shift"] is None
    assert gov["status"] == "review_required"


def test_order_book_extreme_spread_not_laundered_to_zero():
    book = order_book([{"price": 1e308, "quantity": 1}],
                      [{"price": 1.5e308, "quantity": 1}])
    assert book["spread_bps"] == pytest.approx(4000.0)
    assert math.isfinite(book["depth_imbalance"])


def test_order_book_depth_overflow_rejected_not_nan():
    with pytest.raises(ValueError):
        order_book(
            [{"price": 99, "quantity": 1e308}, {"price": 98, "quantity": 1e308}],
            [{"price": 101, "quantity": 1e308}, {"price": 102, "quantity": 1e308}])


def test_execution_sim_nonfinite_outputs_rejected():
    with pytest.raises(ValueError):
        execution_sim(1e308, 1, [{"quantity": 1e308, "price": 1e308}])
    with pytest.raises(ValueError):
        execution_sim(10, 100, [{"quantity": 10, "price": 101}], fee_bps=1e308)
    ok = execution_sim(10, 100, [{"quantity": 10, "price": 101}], fee_bps=10)
    assert ok["live_trading_authorized"] is False
    assert math.isfinite(ok["total_executed_shortfall_bps"])


def test_monte_carlo_nonfinite_and_huge_seed_rejected():
    with pytest.raises(ValueError):
        monte_carlo(1e308, 0, periods=2, paths=10, seed=7)
    with pytest.raises(ValueError):
        monte_carlo(0, 0.01, periods=1, paths=10, seed=10 ** 100000)


def test_attribution_nonfinite_contribution_rejected():
    with pytest.raises(ValueError):
        attribution({"a": [1e308], "b": [0.0]}, {"a": 2, "b": -1})


def test_knowledge_graph_ids_not_coerced():
    with pytest.raises(ValueError):
        knowledge_graph([{"id": 123}, {"id": True}],
                        [{"source": "123", "target": "True", "relation": "x"}])
    with pytest.raises(ValueError):
        knowledge_graph([{"id": "  "}], [])
    out = knowledge_graph([{"id": "a"}, {"id": "b"}],
                          [{"source": "a", "target": "b", "relation": "x"},
                           {"source": 1, "target": "b", "relation": "x"}])
    assert out["invalid_edge_indexes"] == [1]
    assert out["integrity"] == "degraded"


def test_unbounded_collections_rejected():
    big = [0.0] * 100_001
    with pytest.raises(ValueError):
        model_governance(big, [1, 2])
    with pytest.raises(ValueError):
        order_book([{"price": 99, "quantity": 1}] * 100_001,
                   [{"price": 101, "quantity": 1}])
    with pytest.raises(ValueError):
        execution_sim(10, 100, [{"quantity": 0.0001, "price": 100}] * 100_001)
    with pytest.raises(ValueError):
        knowledge_graph([{"id": str(i)} for i in range(100_001)], [])
    with pytest.raises(ValueError):
        news_audit([{"source": "s", "published_at": "junk",
                     "event_time": "junk", "headline": "h"}] * 100_001)
    with pytest.raises(ValueError):
        security_audit([{"role": f"r{i}", "permissions": []}
                        for i in range(100_001)])
    with pytest.raises(ValueError):
        incident_assessment([{"component": f"c{i}", "status": "healthy"}
                             for i in range(100_001)])
    with pytest.raises(ValueError):
        strategy_discovery([[0.0] * 3] * 10_001, [0.01, 0.02, 0.03])
    with pytest.raises(ValueError):
        attribution({f"a{i}": [0.01] for i in range(10_001)},
                    {f"a{i}": 0 for i in range(10_001)})
