"""#377 regression tests: deterministic fail-closed data-quality policy.

Offline fixtures only; passing these is not acceptance against a real
licensed feed and never authorizes live trading.
"""
from osiris_api.research_lab import quality

AS_OF = "2026-12-19T00:00:10Z"
EVENT = "2026-12-19T00:00:05Z"


def rec(value=100.0, **kw):
    base = {"value": value, "event_time": EVENT,
            "source": "feed-a", "symbol": "AAA"}
    base.update(kw)
    return base


def test_single_outlier_cannot_mask_itself_in_small_batch():
    recs = [rec(100.0, id=i, event_time=f"2026-12-19T00:00:0{i}Z")
            for i in range(9)] + [
        rec(100000.0, id=9, event_time="2026-12-19T00:00:09Z")]
    out = quality.score(recs, AS_OF)
    assert not out["pass"] and out["outliers"] == 1
    assert out["rejections"] == [{"index": 9, "reasons": ["outlier"]}]
    assert out["live_trading_authorized"] is False


def test_different_symbol_scales_are_not_pooled():
    # Distinct instants: repeated same-source observations at one instant
    # are duplicates, which is a different defect than outlier pooling.
    recs = [rec(10.0, id=i, event_time=f"2026-12-19T00:00:{i:02d}Z")
            for i in range(10)] + [
        rec(10000.0, id=10 + i, symbol="BBB",
            event_time=f"2026-12-19T00:00:{i:02d}Z") for i in range(10)]
    assert quality.score(recs, AS_OF)["pass"]


def test_no_percentage_tolerance_for_invalid_or_stale():
    invalid = [rec(id=i) for i in range(19)] + [rec(None, id=19)]
    out = quality.score(invalid, AS_OF)
    assert not out["pass"] and out["completeness"] == 0.95
    stale = [rec(id=i) for i in range(19)] + [
        rec(id=19, event_time="2026-12-18T00:00:00Z")]
    out = quality.score(stale, AS_OF)
    assert not out["pass"] and out["stale"] == 1
    assert {"index": 19, "reasons": ["stale"]} in out["rejections"]


def test_provenance_requires_nonblank_string_source_and_symbol():
    for bad in ("  ", 123, None, ["feed-a"]):
        out = quality.score([rec(id=1, source=bad)], AS_OF,
                            require_provenance=True)
        assert not out["pass"] and out["missing_provenance"] == 1
    out = quality.score([rec(id=1, symbol=" ")], AS_OF,
                        require_provenance=True)
    assert not out["pass"] and out["missing_identity"] == 1
    assert quality.score([rec(id=1)], AS_OF, require_provenance=True)["pass"]


def test_same_instant_different_format_is_a_conflict():
    recs = [rec(100.0), rec(999.0, event_time="2026-12-19T00:00:05+00:00")]
    out = quality.score(recs, AS_OF)
    assert not out["pass"] and out["duplicates"] == 1
    assert out["conflicts"] == 1


def test_cross_source_conflict_but_corroboration_passes():
    conflict = [rec(100.0, id=1), rec(101.0, id=2, source="feed-b")]
    out = quality.score(conflict, AS_OF)
    assert not out["pass"] and out["conflicts"] == 1
    corroborated = [rec(100.0, id=1), rec(100.0, id=1, source="feed-b")]
    # Same id from a different source is not a duplicate identity.
    assert quality.score(corroborated, AS_OF)["pass"]


def test_huge_int_value_and_parameters_fail_closed_not_crash():
    out = quality.score([rec(10 ** 400, id=1)], AS_OF)
    assert not out["pass"] and out["invalid"] == 1
    assert not quality.score([rec(id=1)], AS_OF,
                             max_age_seconds=10 ** 400)["pass"]


def test_batch_size_bound_and_deterministic_rejections():
    assert quality.score([rec(id=1)] * (quality.MAX_RECORDS + 1),
                         AS_OF)["reason"] == "too_many_records"
    recs = [rec(id=1), rec(None, id=2, event_time="garbage"), "junk"]
    out = quality.score(recs, AS_OF)
    assert not out["pass"]
    assert [r["index"] for r in out["rejections"]] == [1, 2]
    assert out["rejections"][0]["reasons"] == [
        "invalid_event_time", "invalid_value"]
