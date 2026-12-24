"""Next-gaps slice C research-lab regressions (paper-only).

- discovery multiple-testing duplicate-name check must not be quadratic
  on its bounded 100k-candidate input;
- data-quality sequence reuse under distinct record ids must not pass;
- compliance/reconcile huge ints must fail closed, never crash on the
  int-to-string digit limit.
"""
import pytest

from osiris_api.research_lab import compliance, quality, reconcile
from osiris_api.research_lab.discovery_multiple_testing import adjust_pvalues


class _CountingStr(str):
    comparisons = 0

    def __eq__(self, other):
        type(self).comparisons += 1
        return super().__eq__(other)

    __hash__ = str.__hash__


def test_discovery_duplicate_check_is_not_quadratic():
    n = 2000
    candidates = [{"name": _CountingStr(f"cand-{i}"), "p_value": 0.5}
                  for i in range(n)]
    _CountingStr.comparisons = 0
    out = adjust_pvalues(candidates)
    assert out["total_trials"] == n
    # A list membership scan needs ~n^2/2 equality checks; a set needs ~n.
    assert _CountingStr.comparisons < 10 * n


def test_quality_sequence_reuse_under_distinct_ids_fails():
    records = [
        {"id": "a", "seq": 1, "source": "feed", "symbol": "AAPL",
         "value": 100.0, "event_time": "2026-12-25T00:00:00Z"},
        {"id": "b", "seq": 1, "source": "feed", "symbol": "AAPL",
         "value": 100.0, "event_time": "2026-12-25T00:01:00Z"},
        {"id": "c", "seq": 2, "source": "feed", "symbol": "AAPL",
         "value": 100.0, "event_time": "2026-12-25T00:02:00Z"},
    ]
    out = quality.score(records, "2026-12-25T00:03:00Z",
                        max_age_seconds=3600)
    assert out["pass"] is False
    assert out["duplicate_sequences"] == 1
    assert {"index": 1, "reasons": ["duplicate_sequence"]} in out["rejections"]
    assert out["live_trading_authorized"] is False


def test_compliance_huge_int_evidence_flags_never_crashes():
    huge = 10 ** 5000
    for events, kwargs in (
        ([{"type": "order", "ts": 1, "quantity": huge, "price": 1}], {}),
        ([{"type": "order", "ts": 1, "note": huge}], {}),
        ([{"type": "order", "ts": 1, "id": huge}], {}),
        ([{"type": "order", "ts": 1}], {"burst_min_events": huge}),
        ([{"type": "order", "ts": 1}], {"cancel_ratio_threshold": huge}),
    ):
        out = compliance.review(events, jurisdiction="IN", **kwargs)
        assert out["determination"] == "review_required"
        assert out["flags"]
        assert len(out["evidence_sha256"]) == 64
        assert out["live_trading_authorized"] is False


def test_compliance_huge_int_params_bind_distinct_digests():
    events = [{"type": "order", "ts": 1}]
    one = compliance.review(events, jurisdiction="IN",
                            burst_min_events=10 ** 5000)
    two = compliance.review(events, jurisdiction="IN",
                            burst_min_events=10 ** 5001)
    assert one["evidence_sha256"] != two["evidence_sha256"]


def test_reconcile_huge_int_state_fails_closed_not_digit_crash():
    with pytest.raises(ValueError, match="too_large"):
        reconcile.diff({"a": 10 ** 5000}, {"a": 10 ** 5000})
