"""#415 causal slice: spec validation, bad controls, placebo falsification."""
import pytest

from osiris_api.research_lab import causal

SPEC = {
    "treatment": "signal_on", "outcome": "next_day_return",
    "expected_direction": "positive",
    "treatment_at": "2024-01-10T00:00:00Z",
    "dataset_ref": "pit-snapshot-2024-01-09",
    "falsification_plan": "placebo on pre-period returns",
    "confounders": [{"name": "vol_regime",
                     "measured_at": "2024-01-09T00:00:00Z"}],
}


def test_valid_spec_passes():
    out = causal.validate_spec(SPEC)
    assert out["pass"] and out["confounders"] == ["vol_regime"]
    assert out["live_trading_authorized"] is False


def test_bad_control_and_missing_pieces_fail():
    spec = dict(SPEC, confounders=[{"name": "post_vol",
                                    "measured_at": "2024-01-11T00:00:00Z"}])
    out = causal.validate_spec(spec)
    assert not out["pass"] and "bad control" in out["problems"][0]

    for broken in ({}, dict(SPEC, falsification_plan=""),
                   dict(SPEC, confounders=[]),
                   dict(SPEC, expected_direction="up"),
                   dict(SPEC, treatment_at="2024-01-10")):
        assert not causal.validate_spec(broken)["pass"]


def test_effect_exact_permutation():
    out = causal.estimate_effect([10, 11, 12, 13], [0, 1, 2, 3])
    assert out["effect"] == 10.0 and out["method"] == "exact"
    assert out["p_value"] < 0.05 and out["verdict"] == "effect_detected"
    null = causal.estimate_effect([1, 2, 3, 4], [1, 2, 3, 4])
    assert null["effect"] == 0.0 and null["verdict"] == "no_effect_detected"


def test_placebo_falsifies_design():
    out = causal.estimate_effect(
        [10, 11, 12, 13], [0, 1, 2, 3],
        placebo_treated=[10, 11, 12, 13], placebo_control=[0, 1, 2, 3])
    assert out["falsified"] and out["verdict"] == "falsified_by_placebo"
    clean = causal.estimate_effect(
        [10, 11, 12, 13], [0, 1, 2, 3],
        placebo_treated=[1, 2, 3, 4], placebo_control=[1, 2, 3, 4])
    assert not clean["falsified"]


def test_seeded_permutation_is_deterministic_and_validates():
    treated = [float(i) for i in range(20, 40)]
    control = [float(i) for i in range(20)]
    a = causal.estimate_effect(treated, control, seed=3)
    assert a == causal.estimate_effect(treated, control, seed=3)
    assert a["method"] == "permutation" and a["significant"]
    with pytest.raises(ValueError):
        causal.estimate_effect([1.0], [1.0, 2.0])
    with pytest.raises(ValueError):
        causal.estimate_effect([1.0, float("inf")], [1.0, 2.0])
    with pytest.raises(ValueError):
        causal.estimate_effect([1, 2], [1, 2], placebo_treated=[1, 2])
