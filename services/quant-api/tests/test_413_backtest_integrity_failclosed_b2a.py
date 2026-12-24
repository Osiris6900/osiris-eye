"""#413 slice B2a: backtest-integrity fail-closed regressions (paper-only).

Reproduced on main d501b11:
* corrupt falsy ``member_to`` (0/False/""/[]/{}) was laundered into
  open-ended membership, so a post-delisting trade passed survivorship;
* finite-but-huge costs overflowed the totals to ``inf`` with pass=True;
* the reproducibility fingerprint laundered distinct configs together
  (int vs string keys, tuple vs list, arbitrary objects via
  ``default=str``, NaN/Infinity) and accepted placeholder refs
  ("TODO"/"latest") and an empty config.
"""
import math

import pytest

from osiris_api.research_lab import backtest_integrity as bi

TRADE = {"symbol": "DEAD", "time": "2025-01-03T10:00:00Z",
         "fee": 1.0, "slippage": 0.5}


@pytest.mark.parametrize("bad_end", [0, False, "", [], {}, 12345])
def test_corrupt_member_to_is_not_open_ended_membership(bad_end):
    universe = [{"symbol": "DEAD",
                 "member_from": "2020-01-01T00:00:00Z",
                 "member_to": bad_end}]
    out = bi.audit(universe, [TRADE])
    assert out["pass"] is False
    assert out["violations"][0]["kind"] == "universe"


def test_null_member_to_still_means_current_member():
    universe = [{"symbol": "DEAD",
                 "member_from": "2020-01-01T00:00:00Z",
                 "member_to": None}]
    assert bi.audit(universe, [TRADE])["pass"] is True


def test_cost_total_overflow_fails_closed_with_finite_totals():
    universe = [{"symbol": "AAA",
                 "member_from": "2020-01-01T00:00:00Z",
                 "member_to": None}]
    trade = {"symbol": "AAA", "time": "2022-01-03T10:00:00Z",
             "fee": 1e308, "slippage": 1e308}
    out = bi.audit(universe, [trade, dict(trade)])
    assert out["pass"] is False
    assert [v["kind"] for v in out["violations"]] == ["costs", "costs"]
    assert math.isfinite(out["total_fees"])
    assert math.isfinite(out["total_slippage"])
    assert out["live_trading_authorized"] is False


@pytest.mark.parametrize("config", [
    {},                                  # empty config pins nothing
    {1: "a"},                            # int key collides with "1"
    {"x": (1, 2)},                       # tuple collides with list
    {"x": float("nan")},
    {"x": float("inf")},
    {"x": object()},                     # default=str laundering
    {"x": {"y": float("-inf")}},         # nested non-finite
])
def test_fingerprint_rejects_non_json_config(config):
    with pytest.raises(ValueError):
        bi.reproducibility_fingerprint(config, "abc123", "83763fc")


@pytest.mark.parametrize("dataset_hash,code_version", [
    ("TODO", "83763fc"), ("abc123", "latest"), ("abc123", "main"),
    (" placeholder ", "83763fc"), ("abc123", "v1\n"),
])
def test_fingerprint_rejects_placeholder_refs(dataset_hash, code_version):
    with pytest.raises(ValueError):
        bi.reproducibility_fingerprint(
            {"window": 20}, dataset_hash, code_version)


def test_fingerprint_still_deterministic_for_honest_inputs():
    a = bi.reproducibility_fingerprint(
        {"window": 20, "nested": {"flags": [True, None, 1.5]}},
        "abc123", "83763fc")
    b = bi.reproducibility_fingerprint(
        {"nested": {"flags": [True, None, 1.5]}, "window": 20},
        "abc123", "83763fc")
    assert a == b and len(a) == 64
