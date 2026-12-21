"""#415 data lineage: hash-linked source->...->paper_fill chain."""
import copy

import pytest

from osiris_api.research_lab import lineage


def _records():
    return {
        "source": {"id": "feed-snapshot-1", "timestamp":
                   "2024-01-10T09:00:00Z", "symbol": "AAA"},
        "transformation": {"version": "features-v3", "timestamp":
                           "2024-01-10T09:00:05Z"},
        "model": {"version": "ridge-2024-01", "timestamp":
                  "2024-01-10T09:00:06Z", "score": 0.42},
        "risk_decision": {"id": "risk-99", "timestamp":
                          "2024-01-10T09:00:07Z", "approved": True},
        "paper_fill": {"id": "fill-1", "timestamp":
                       "2024-01-10T09:00:08Z", "qty": 10, "price": 100.0},
    }


def test_chain_builds_and_verifies():
    built = lineage.build_chain(_records())
    out = lineage.verify_chain(built["chain"])
    assert out["pass"] and out["head_hash"] == built["head_hash"]
    assert out["stages"] == list(lineage.LINEAGE_STAGES)
    assert out["live_trading_authorized"] is False


def test_tampering_any_stage_breaks_verification():
    built = lineage.build_chain(_records())
    tampered = copy.deepcopy(built["chain"])
    tampered[2]["record"]["score"] = 0.99  # rewrite model output
    out = lineage.verify_chain(tampered)
    assert not out["pass"] and out["reason"] == "hash_mismatch"
    assert out["stage"] == "model"

    dropped = built["chain"][:-1]
    assert not lineage.verify_chain(dropped)["pass"]
    swapped = copy.deepcopy(built["chain"])
    swapped[0], swapped[1] = swapped[1], swapped[0]
    assert not lineage.verify_chain(swapped)["pass"]


def test_missing_stage_and_time_travel_fail_closed():
    records = _records()
    del records["risk_decision"]
    with pytest.raises(ValueError):
        lineage.build_chain(records)

    records = _records()
    records["paper_fill"]["timestamp"] = "2024-01-10T08:00:00Z"
    with pytest.raises(ValueError):
        lineage.build_chain(records)

    records = _records()
    records["model"] = {"timestamp": "2024-01-10T09:00:06Z"}  # no version
    with pytest.raises(ValueError):
        lineage.build_chain(records)
