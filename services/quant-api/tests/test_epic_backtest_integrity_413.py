"""#413 backtest integrity: survivorship, lookahead, costs, fingerprint."""
import pytest

from osiris_api.research_lab import backtest_integrity as bi

UNIVERSE = [
    {"symbol": "AAA", "member_from": "2020-01-01T00:00:00Z",
     "member_to": None},
    {"symbol": "DEAD", "member_from": "2020-01-01T00:00:00Z",
     "member_to": "2021-06-01T00:00:00Z"},
    {"symbol": "NEW", "member_from": "2023-01-01T00:00:00Z",
     "member_to": None},
]


def _trade(symbol, time, fee=1.0, slippage=0.5):
    return {"symbol": symbol, "time": time, "fee": fee,
            "slippage": slippage}


def test_honest_backtest_passes_with_fingerprint():
    out = bi.audit(
        UNIVERSE,
        [_trade("AAA", "2022-01-03T10:00:00Z"),
         _trade("DEAD", "2021-01-03T10:00:00Z")],
        [{"name": "mom", "available_at": "2022-01-03T09:00:00Z",
          "decision_time": "2022-01-03T10:00:00Z"}],
        config={"window": 20}, dataset_hash="abc123",
        code_version="83763fc")
    assert out["pass"] and len(out["fingerprint"]) == 64
    assert out["total_fees"] == 2.0 and out["total_slippage"] == 1.0
    assert out["live_trading_authorized"] is False


def test_survivorship_violations():
    out = bi.audit(UNIVERSE, [
        _trade("DEAD", "2022-01-03T10:00:00Z"),   # after delisting
        _trade("NEW", "2022-01-03T10:00:00Z"),    # before joining
        _trade("GHOST", "2022-01-03T10:00:00Z"),  # never a member
    ])
    assert not out["pass"]
    assert [v["kind"] for v in out["violations"]] == ["survivorship"] * 3


def test_lookahead_and_missing_costs():
    trade = _trade("AAA", "2022-01-03T10:00:00Z")
    del trade["slippage"]
    out = bi.audit(UNIVERSE, [trade], [
        {"name": "future_eps",
         "available_at": "2022-02-01T00:00:00Z",
         "decision_time": "2022-01-03T10:00:00Z"}])
    assert [v["kind"] for v in out["violations"]] == ["costs", "lookahead"]


def test_naive_timestamps_and_empty_universe_fail_closed():
    out = bi.audit([], [_trade("AAA", "2022-01-03T10:00:00")])
    kinds = [v["kind"] for v in out["violations"]]
    assert kinds == ["universe", "trade_time"]


def test_fingerprint_is_deterministic_and_sensitive():
    a = bi.reproducibility_fingerprint({"b": 1, "a": 2}, "h", "v1")
    assert a == bi.reproducibility_fingerprint({"a": 2, "b": 1}, "h", "v1")
    assert a != bi.reproducibility_fingerprint({"a": 2, "b": 1}, "h2", "v1")
    with pytest.raises(ValueError):
        bi.reproducibility_fingerprint({"a": 1}, "", "v1")
    # Partial reproducibility inputs are a violation, not ignored.
    out = bi.audit(UNIVERSE, [], config={"a": 1})
    assert [v["kind"] for v in out["violations"]] == ["reproducibility"]
