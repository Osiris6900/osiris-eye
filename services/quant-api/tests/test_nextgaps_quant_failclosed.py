"""Next-gaps slice A regressions: consensus identity + tick coercion.

Paper-only. A single observer must not manufacture mesh consensus, case
variants are one source, non-finite deviation bounds fail closed, and
the tick adapter must not coerce bool/float/dict JSON values past the
strict ingest gate.
"""
import math

import pytest

from osiris_api.adapters.ultra_fast_feed import (
    MAX_SUBSCRIBERS_PER_SYMBOL,
    OSIRISUltraFastAdapter,
    UltraFastMarketFeed,
)
from osiris_api.mesh_market_intelligence import (
    consensus_price,
    quote_value,
    source_weights_from_reports,
    weighted_consensus_price,
)

NOW_NS = 1_800_000_000_000_000_000


def _reports(observers, sources, values):
    return [{"observer": o, "source": s, "value": v}
            for o, s, v in zip(observers, sources, values)]


def test_single_observer_cannot_manufacture_consensus():
    reports = _reports(["same"] * 3, ["a", "b", "c"], [100.0] * 3)
    verdict = consensus_price(reports)
    assert verdict["accepted"] is False
    assert verdict["reason"] == "observer_quorum_not_met"
    assert verdict["observers"] == 1
    weighted = weighted_consensus_price(reports, weights={})
    assert weighted["accepted"] is False
    assert weighted["reason"] == "observer_quorum_not_met"


def test_case_variant_sources_are_one_source():
    reports = _reports(["p1", "p2", "p3"],
                       ["Coinbase", "coinbase", " COINBASE "], [100.0] * 3)
    verdict = consensus_price(reports, min_sources=3)
    assert verdict["accepted"] is False
    assert verdict["reason"] == "source_quorum_not_met"
    assert verdict["sources"] == 1


def test_missing_or_nonstring_observer_rejected():
    for bad in ({"source": "a", "value": 100.0},
                {"observer": 7, "source": "a", "value": 100.0},
                {"observer": "  ", "source": "a", "value": 100.0}):
        with pytest.raises(ValueError):
            consensus_price([bad])


def test_nonfinite_deviation_and_bool_bounds_fail_closed():
    reports = _reports(["p1", "p2", "p3"], ["a", "b", "c"],
                       [100.0, 100.0, 100000.0])
    for kwargs in ({"max_deviation_pct": math.inf},
                   {"max_deviation_pct": math.nan},
                   {"max_deviation_pct": True},
                   {"min_observers": True},
                   {"min_observers": 2.5},
                   {"min_sources": "2"}):
        with pytest.raises(ValueError, match="invalid_consensus_bounds"):
            consensus_price(reports, **kwargs)


def test_bool_report_value_and_quote_rejected():
    reports = _reports(["p1", "p2", "p3"], ["a", "b", "c"], [True] * 3)
    with pytest.raises(ValueError):
        consensus_price(reports)
    with pytest.raises(ValueError):
        source_weights_from_reports([{"source": "a", "value": True}])
    with pytest.raises(ValueError):
        quote_value({"payload": '{"last": true}'})


def test_source_weights_nonfinite_bounds_rejected():
    with pytest.raises(ValueError, match="invalid_weight_bounds"):
        source_weights_from_reports(
            [{"source": "a", "value": 100.0}], scale_pct=math.inf)


def _message(**overrides):
    message = {"s": "BTCUSDT", "p": "100", "q": "0.1",
               "T": (NOW_NS - 1_000_000) // 1_000_000, "t": 123}
    message.update(overrides)
    return message


def test_adapter_rejects_bool_and_coerced_tick_fields():
    adapter = OSIRISUltraFastAdapter()
    for bad in (_message(p=True), _message(q=False), _message(t=True),
                _message(s={"x": 1}), _message(s=123),
                _message(T=(NOW_NS // 1_000_000) + 0.9),
                _message(t=2.9), _message(p="1_000"), _message(p=""),
                _message(p=[100]), "not-a-dict"):
        assert not adapter.process_websocket_message(bad, received_ns=NOW_NS)
    assert adapter.feed.stats()["accepted"] == 0
    assert adapter.process_websocket_message(_message(), received_ns=NOW_NS)


def test_feed_bounds_symbol_age_and_subscribers():
    feed = UltraFastMarketFeed()
    assert not feed.ingest("X" * 65, 1, 1, NOW_NS - 1, 1, received_ns=NOW_NS)
    assert not feed.ingest("X\x00Y", 1, 1, NOW_NS - 1, 1, received_ns=NOW_NS)
    for bad_age in (0, -1, True, 1.5, "100"):
        with pytest.raises(ValueError):
            UltraFastMarketFeed(max_age_ns=bad_age)
    for _ in range(MAX_SUBSCRIBERS_PER_SYMBOL):
        feed.subscribe("BTCUSDT", lambda tick: None)
    with pytest.raises(ValueError):
        feed.subscribe("BTCUSDT", lambda tick: None)
