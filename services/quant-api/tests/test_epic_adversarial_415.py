"""#415 adversarial simulator: deterministic synthetic scenarios, gate."""
import pytest

from osiris_api.research_lab import adversarial as adv


def test_generation_is_deterministic_and_labelled_synthetic():
    for scenario in adv.SCENARIOS:
        first = adv.generate(scenario, seed=11)
        assert first == adv.generate(scenario, seed=11)
        assert first != adv.generate(scenario, seed=12)
        assert all(t["source"] == "synthetic" for t in first)


def test_gate_rejects_corruption_not_real_moves():
    stale = adv.evaluate_gate(adv.generate("stale_feed"))
    assert stale["reasons"] == {"stale": 15} and stale["accepted"] == 25

    spoof = adv.evaluate_gate(adv.generate("spoof_artifact"))
    assert spoof["reasons"]["crossed_book"] > 0
    assert spoof["reasons"]["price_jump"] > 0
    # No crossed tick is ever accepted.
    ticks = adv.generate("spoof_artifact")
    for tick, verdict in zip(ticks, spoof["verdicts"]):
        if tick["bid"] > tick["ask"]:
            assert not verdict["accepted"]

    flash = adv.evaluate_gate(adv.generate("flash_spike"))
    assert flash["reasons"] == {"price_jump": 1}

    # A genuine crash / post-outage reopen is admitted tick-by-tick; the
    # gate blocks artifacts, it does not freeze the market.
    crash = adv.evaluate_gate(adv.generate("crash"))
    assert crash["rejected"] == 0
    assert adv.generate("crash")[-1]["last"] < 60.0
    assert adv.evaluate_gate(adv.generate("venue_outage"))["rejected"] == 0
    assert crash["live_trading_authorized"] is False


def test_gate_fail_closed_on_malformed_and_replay():
    ticks = adv.generate("crash", ticks=8)
    ticks.append(dict(ticks[-1]))  # replayed seq
    ticks.append({"seq": 99, "t": 9.0, "bid": float("nan"),
                  "ask": 1.0, "last": 1.0})
    ticks.append("garbage")
    out = adv.evaluate_gate(ticks)
    assert out["reasons"] == {"out_of_order": 1, "malformed": 2}


def test_invalid_inputs_raise():
    with pytest.raises(ValueError):
        adv.generate("moon")
    with pytest.raises(ValueError):
        adv.generate("crash", ticks=2)
    with pytest.raises(ValueError):
        adv.evaluate_gate([], max_age_seconds=-1)
