"""#415 formal-verification slice: trace invariants + bounded model check."""
from osiris_api.research_lab import invariants


def _good_trace():
    return [
        {"type": "order", "id": "o1", "mode": "paper", "symbol": "AAA",
         "qty": 10, "price": 100.0},
        {"type": "fill", "order_id": "o1", "qty": 10, "price": 100.0,
         "side": "buy"},
        {"type": "ledger", "txn_id": "t1", "entries": [
            {"account": "cash", "amount": -1000.0},
            {"account": "position:AAA", "amount": 1000.0}]},
        {"type": "kill_switch", "engaged": True},
        {"type": "kill_switch", "engaged": False},
    ]


def test_clean_trace_passes():
    out = invariants.check_trace(_good_trace(), max_exposure=1000.0)
    assert out["pass"] and out["violations"] == []
    assert out["live_trading_authorized"] is False


def test_live_or_unlabelled_order_is_violation():
    for mode in ("live", None, "PAPER"):
        trace = [{"type": "order", "id": "o1", "mode": mode,
                   "symbol": "AAA", "qty": 1, "price": 1.0}]
        out = invariants.check_trace(trace, 10.0)
        assert not out["pass"]
        assert out["violations"][0]["invariant"] == "no_live_orders"


def test_kill_switch_exposure_idempotency_and_overfill():
    trace = [
        {"type": "kill_switch", "engaged": True},
        {"type": "order", "id": "o1", "mode": "paper", "symbol": "AAA",
         "qty": 10, "price": 100.0},
        {"type": "order", "id": "o1", "mode": "paper", "symbol": "AAA",
         "qty": 1, "price": 1.0},
        {"type": "fill", "order_id": "o1", "qty": 11, "price": 100.0,
         "side": "buy"},
    ]
    kinds = [v["invariant"] for v in
             invariants.check_trace(trace, 500.0)["violations"]]
    assert kinds == ["kill_switch", "idempotency", "fill_within_order",
                     "exposure_limit"]


def test_ledger_conservation_and_unknown_fill():
    trace = [
        {"type": "fill", "order_id": "ghost", "qty": 1, "price": 1.0,
         "side": "buy"},
        {"type": "ledger", "txn_id": "t", "entries": [
            {"account": "cash", "amount": -5.0}]},
        {"type": "mystery"},
        "not-a-dict",
    ]
    kinds = [v["invariant"] for v in
             invariants.check_trace(trace, 10.0)["violations"]]
    assert kinds == ["known_order", "ledger_conservation", "well_formed",
                     "well_formed"]


def test_malformed_parameters_fail_closed():
    assert not invariants.check_trace(None, 1.0)["pass"]
    assert not invariants.check_trace([], float("nan"))["pass"]
    assert invariants.check_trace([], 0.0)["pass"]


def test_bounded_model_check_proves_paper_guards():
    out = invariants.verify_paper_order_guards(max_exposure_units=3,
                                               max_depth=10)
    assert out["pass"] and out["counterexample"] is None
    # exposure -3..3 x kill on/off; live is unreachable
    assert out["states_checked"] == 14
    assert out["transitions"] > out["states_checked"]


def test_model_checker_finds_counterexample_in_broken_system():
    # Broken guard: buys ignore the kill switch and the exposure limit.
    def step(state, action):
        exposure, kill = state
        if action == "buy":
            return (exposure + 1, kill)
        if action == "engage_kill":
            return (exposure, True)
        return state

    out = invariants.verify_transition_system(
        (0, False), ("buy", "engage_kill"), step,
        lambda s: abs(s[0]) <= 2, max_depth=6)
    assert not out["pass"]
    assert out["counterexample"] == ["buy", "buy", "buy"]
