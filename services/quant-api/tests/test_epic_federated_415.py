"""#415 federated slice: authorization, poisoning resistance, quorum."""
from osiris_api.research_lab import federated

AUTH = ["a", "b", "c", "d", "mallory"]


def _updates():
    return [{"participant": p, "vector": v} for p, v in [
        ("a", [1.0, 2.0]), ("b", [1.1, 1.9]), ("c", [0.9, 2.1]),
        ("d", [1.0, 2.0]), ("mallory", [9.0, 9.0])]]


def test_median_resists_byzantine_minority():
    out = federated.aggregate(_updates(), AUTH, max_norm=20.0)
    assert out["pass"] and out["aggregate"] == [1.0, 2.0]
    # A plain mean would be dragged to ~2.6; the median is not.
    assert out["live_trading_authorized"] is False


def test_trimmed_mean():
    out = federated.aggregate(_updates(), AUTH, method="trimmed_mean",
                              max_norm=20.0)
    assert out["pass"]
    assert abs(out["aggregate"][0] - 1.0) < 0.1


def test_unauthorized_duplicate_and_overnorm_rejected():
    updates = _updates() + [
        {"participant": "eve", "vector": [0.0, 0.0]},
        {"participant": "a", "vector": [5.0, 5.0]},
    ]
    out = federated.aggregate(updates, AUTH, max_norm=3.0)
    reasons = {r["participant"]: r["reason"] for r in out["rejected"]}
    assert reasons["eve"] == "unauthorized"
    assert reasons["a"] == "duplicate_update"
    assert reasons["mallory"] == "norm_exceeded"
    assert out["pass"] and out["accepted"] == ["a", "b", "c", "d"]


def test_quorum_and_malformed_fail_closed():
    out = federated.aggregate(_updates()[:2], AUTH, min_participants=3)
    assert not out["pass"] and out["aggregate"] is None
    assert out["reason"] == "quorum_not_met"
    bad = [{"participant": "a", "vector": [float("nan")]},
           {"participant": "b", "vector": [1.0, 2.0]},
           {"participant": "c", "vector": [1.0]}]
    out = federated.aggregate(bad, AUTH, min_participants=1)
    assert [r["reason"] for r in out["rejected"]] == [
        "malformed_vector", "dimension_mismatch"]
    assert not federated.aggregate([], [])["pass"]
    assert not federated.aggregate(_updates(), "abcd")["pass"]


def test_poisoning_screen_flags_outlier():
    out = federated.poisoning_screen(_updates(), max_distance=1.0)
    assert out["pass"]
    assert [f["participant"] for f in out["flagged"]] == ["mallory"]
    assert not federated.poisoning_screen([], max_distance=1.0)["pass"]
