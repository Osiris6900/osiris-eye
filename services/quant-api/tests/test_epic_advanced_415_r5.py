"""#415 round-5 slices: distributed training, research-agent sandbox,
marketplace (no payments), CPU parity harness, paper-pipeline lineage."""
import copy

import pytest

from osiris_api.research_lab import (
    distributed_training as dt,
    hardware_parity as hp,
    lineage,
    marketplace as mp,
    paper_lineage,
    research_agent as ra,
)
from osiris_api.research_lab.backtest_integrity import (
    reproducibility_fingerprint,
)

LIMITS = {"max_workers": 4, "max_steps": 100, "max_compute_units": 10_000,
          "max_cost_units": 1_000, "max_restarts": 2}
WORKERS = [
    {"id": "w2", "synthetic": True, "compute_units_per_step": 3,
     "cost_units_per_step": 1},
    {"id": "w1", "synthetic": True, "compute_units_per_step": 2,
     "cost_units_per_step": 1},
]
CONFIG = {"model": "ridge", "seed": 7}


# --- 1. distributed training ------------------------------------------------

def test_plan_deterministic_shards_and_totals():
    plan = dt.plan_run(CONFIG, WORKERS, steps=10, limits=LIMITS)
    assert plan["pass"] and plan["synthetic_only"]
    assert [s["worker"] for s in plan["shards"]] == ["w1", "w2"]
    assert plan["total_compute_units"] == 50
    assert plan["total_cost_units"] == 20
    assert plan["live_trading_authorized"] is False
    again = dt.plan_run(CONFIG, list(reversed(WORKERS)), steps=10,
                        limits=LIMITS)
    assert again["final_checkpoint_id"] == plan["final_checkpoint_id"]


def test_plan_hard_limits_and_non_synthetic_refused():
    assert dt.plan_run(CONFIG, WORKERS, steps=101,
                       limits=LIMITS)["reason"] == "steps_exceed_limit"
    tight = {**LIMITS, "max_compute_units": 49}
    assert dt.plan_run(CONFIG, WORKERS, steps=10,
                       limits=tight)["reason"] == "compute_exceeds_limit"
    tight = {**LIMITS, "max_cost_units": 19}
    assert dt.plan_run(CONFIG, WORKERS, steps=10,
                       limits=tight)["reason"] == "cost_exceeds_limit"
    real = [dict(WORKERS[0], synthetic=False)]
    assert dt.plan_run(CONFIG, real, steps=1,
                       limits=LIMITS)["reason"] == \
        "non_synthetic_worker_refused"
    over_cap = {**LIMITS, "max_workers": 10_000}
    assert dt.plan_run(CONFIG, WORKERS, steps=1,
                       limits=over_cap)["reason"] == \
        "max_workers_exceeds_hard_cap"
    dup = [WORKERS[0], WORKERS[0]]
    assert not dt.plan_run(CONFIG, dup, steps=1, limits=LIMITS)["pass"]


def test_checkpoint_chain_identity_and_tamper():
    first = dt.checkpoint_id(CONFIG, 10, None)
    second = dt.checkpoint_id(CONFIG, 20, first)
    chain = [{"step": 10, "parent_id": None, "id": first},
             {"step": 20, "parent_id": first, "id": second}]
    out = dt.verify_checkpoint_chain(CONFIG, chain)
    assert out["pass"] and out["head_checkpoint_id"] == second
    tampered = copy.deepcopy(chain)
    tampered[1]["id"] = dt.checkpoint_id({"model": "other"}, 20, first)
    assert not dt.verify_checkpoint_chain(CONFIG, tampered)["pass"]
    assert not dt.verify_checkpoint_chain(CONFIG, chain[::-1])["pass"]
    with pytest.raises(ValueError):
        dt.checkpoint_id(CONFIG, 0, None)


def test_fault_recovery_state_machine():
    ckpt = dt.checkpoint_id(CONFIG, 10, None)
    assert dt.transition("pending", "start")["state"] == "running"
    assert not dt.transition("pending", "complete")["pass"]
    out = dt.transition("running", "worker_failure", restarts_used=0,
                        max_restarts=2, checkpoint=ckpt)
    assert out["pass"] and out["state"] == "recovering"
    out = dt.transition("recovering", "recover", restarts_used=0,
                        max_restarts=2)
    assert out["state"] == "running" and out["restarts_used"] == 1
    # No checkpoint -> failed, never a blind restart.
    out = dt.transition("running", "worker_failure", max_restarts=2)
    assert out["state"] == "failed"
    # Restart budget exhausted -> failed.
    out = dt.transition("running", "worker_failure", restarts_used=2,
                        max_restarts=2, checkpoint=ckpt)
    assert out["state"] == "failed"
    assert out["reason"] == "restart_budget_exhausted"
    assert not dt.transition("completed", "start")["pass"]


# --- 2. research-agent sandbox ----------------------------------------------

BUDGET = {"max_steps": 5, "max_compute_units": 100, "max_wall_seconds": 60,
          "allowed_tools": ["backtest", "feature_scan"]}
BACKTEST = {"config": {"lookback": 3}, "dataset_hash": "ds-1",
            "code_version": "v1"}
BACKTEST["expected_fingerprint"] = reproducibility_fingerprint(
    BACKTEST["config"], "ds-1", "v1")
STEPS = [{"tool": "backtest", "compute_units": 40, "wall_seconds": 10},
         {"tool": "feature_scan", "compute_units": 10, "wall_seconds": 5}]


def _approval(**over):
    base = {"approver": "hayat", "decision": "approved",
            "approved_fingerprint": BACKTEST["expected_fingerprint"]}
    return {**base, **over}


def test_agent_authorized_only_with_human_approval():
    out = ra.evaluate_session("agent-1", STEPS, budget=BUDGET,
                              backtest=BACKTEST, approval=_approval())
    assert out["pass"] and out["authorized"]
    assert out["scope"] == "paper_research_only"
    assert out["live_trading_authorized"] is False
    out = ra.evaluate_session("agent-1", STEPS, budget=BUDGET,
                              backtest=BACKTEST)
    assert not out["pass"] and out["reason"] == "human_approval_required"
    out = ra.evaluate_session("agent-1", STEPS, budget=BUDGET,
                              backtest=BACKTEST,
                              approval=_approval(approver="agent-1"))
    assert out["reason"] == "self_approval_refused"
    out = ra.evaluate_session(
        "agent-1", STEPS, budget=BUDGET, backtest=BACKTEST,
        approval=_approval(approved_fingerprint="0" * 64))
    assert out["reason"] == "approval_fingerprint_mismatch"


def test_agent_budget_tool_and_fingerprint_fail_closed():
    over = STEPS + [{"tool": "backtest", "compute_units": 60,
                     "wall_seconds": 1}]
    out = ra.evaluate_session("a", over, budget=BUDGET, backtest=BACKTEST,
                              approval=_approval())
    assert out["reason"] == "compute_budget_exceeded"
    bad_tool = [{"tool": "place_order", "compute_units": 1,
                 "wall_seconds": 1}]
    out = ra.evaluate_session("a", bad_tool, budget=BUDGET,
                              backtest=BACKTEST, approval=_approval())
    assert out["reason"] == "tool_not_allowlisted"
    evil_budget = {**BUDGET, "allowed_tools": ["shell"]}
    assert ra.evaluate_session("a", STEPS, budget=evil_budget,
                               backtest=BACKTEST)["reason"] == \
        "forbidden_tool_in_allowlist"
    stale = {**BACKTEST, "expected_fingerprint": "f" * 64}
    out = ra.evaluate_session("a", STEPS, budget=BUDGET, backtest=stale,
                              approval=_approval())
    assert out["reason"] == "backtest_fingerprint_mismatch"
    many = STEPS * 3
    assert ra.evaluate_session("a", many, budget=BUDGET,
                               backtest=BACKTEST)["reason"] == \
        "steps_exceed_budget"


# --- 3. marketplace ----------------------------------------------------------

def _listing(**over):
    base = {
        "title": "Momentum paper strategy",
        "provenance": {"author_id": "author-1", "strategy_id": "mom-1",
                       "version": "1.0", "lineage_head_hash": "a" * 64,
                       "backtest_fingerprint": "b" * 64},
        "disclosure": {"risks": "drawdowns possible",
                       "limitations": "synthetic data only",
                       "data_sources": "public candles",
                       "paper_only": True},
    }
    return {**base, **over}


def test_listing_validation_and_no_payments():
    out = mp.validate_listing(_listing())
    assert out["pass"] and len(out["listing_id"]) == 64
    assert out["payments_enabled"] is False
    assert mp.validate_listing(_listing(price_usd=10))["reason"] == \
        "payments_out_of_scope"
    bad = _listing()
    bad["disclosure"] = {**bad["disclosure"], "paper_only": False}
    assert not mp.validate_listing(bad)["pass"]
    claim = _listing(performance_claims={"return_pct": 50})
    assert not mp.validate_listing(claim)["pass"]
    ok_claim = _listing(performance_claims={
        "methodology": "walk-forward", "period": "2024",
        "hypothetical": True})
    assert mp.validate_listing(ok_claim)["pass"]
    hype = _listing(summary="guaranteed profit, risk-free")
    assert mp.validate_listing(hype)["reason"] == \
        "guaranteed_return_language_refused"


def test_review_workflow_and_entitlement_deny_by_default():
    state = "draft"
    state = mp.review_transition(state, "submit",
                                 author_id="author-1")["state"]
    state = mp.review_transition(state, "begin_review",
                                 author_id="author-1",
                                 reviewer_id="rev-1")["state"]
    assert state == "in_review"
    # Author cannot self-review; checklist is mandatory.
    assert not mp.review_transition(
        state, "approve", author_id="author-1",
        reviewer_id="author-1",
        checklist={k: True for k in mp.REVIEW_CHECKLIST})["pass"]
    assert mp.review_transition(
        state, "approve", author_id="author-1", reviewer_id="rev-1",
        checklist={})["reason"] == "review_checklist_incomplete"
    state = mp.review_transition(
        state, "approve", author_id="author-1", reviewer_id="rev-1",
        checklist={k: True for k in mp.REVIEW_CHECKLIST})["state"]
    assert state == "approved_for_listing"

    listing_id = mp.validate_listing(_listing())["listing_id"]
    now = "2026-12-22T00:00:00Z"
    grant = [{"user_id": "u1", "listing_id": listing_id,
              "scope": "paper_use", "expires_at": "2027-01-01T00:00:00Z"}]
    out = mp.check_entitlement(listing_id=listing_id, listing_state=state,
                               grants=grant, user_id="u1",
                               action="paper_use", now=now)
    assert out["entitled"] and out["live_trading_authorized"] is False
    # Deny by default: no grant, expired grant, unapproved, live use.
    for kwargs in (
            dict(grants=[], user_id="u1", action="paper_use"),
            dict(grants=[{**grant[0],
                          "expires_at": "2026-01-01T00:00:00Z"}],
                 user_id="u1", action="paper_use"),
            dict(grants=grant, user_id="u2", action="paper_use"),
            dict(grants=grant, user_id="u1", action="live_use")):
        out = mp.check_entitlement(listing_id=listing_id,
                                   listing_state=state, now=now, **kwargs)
        assert not out["entitled"]
    out = mp.check_entitlement(listing_id=listing_id,
                               listing_state="in_review", grants=grant,
                               user_id="u1", action="paper_use", now=now)
    assert not out["entitled"]


# --- 4. hardware parity -------------------------------------------------------

def test_cpu_parity_and_determinism():
    series = [100.0, 101.0, 99.5, 102.25, 103.0]
    reference = hp.reference_ewma(series, 0.2)
    out = hp.benchmark_harness(series, [
        {"name": "cpu-candidate", "device": "cpu",
         "runs": [reference, list(reference)]}])
    assert out["pass"] and out["gpu_verified"] is False
    assert out["device_claim"] == "cpu_only"
    assert out["candidates"][0]["max_abs_diff"] == 0.0


def test_gpu_claim_and_nondeterminism_rejected():
    series = [1.0, 2.0, 3.0]
    reference = hp.reference_ewma(series, 0.5)
    out = hp.benchmark_harness(series, [
        {"name": "gpu-claim", "device": "gpu",
         "runs": [reference, reference]}], alpha=0.5)
    assert not out["pass"]
    assert out["candidates"][0]["reason"] == "device_claim_not_verified"
    jitter = [reference, [x + 1e-12 for x in reference]]
    out = hp.benchmark_harness(series, [
        {"name": "jitter", "device": "cpu", "runs": jitter}], alpha=0.5)
    assert not out["pass"]
    assert out["candidates"][0]["reason"] == "nondeterministic_outputs"
    wrong = [[x + 1 for x in reference]] * 2
    out = hp.benchmark_harness(series, [
        {"name": "wrong", "device": "cpu", "runs": wrong}], alpha=0.5)
    assert out["candidates"][0]["reason"] == "parity_failed"
    with pytest.raises(ValueError):
        hp.reference_ewma([1.0, float("nan")], 0.5)


# --- 5. paper-pipeline lineage wiring ----------------------------------------

def _paper_result():
    return {
        "pipeline_run_id": "pipeline-abc", "provider": "coinbase",
        "symbol": "BTC-USD", "decision_time": "2026-12-22T00:01:00+00:00",
        "market": {"observed_at": "2026-12-22T00:00:00+00:00",
                   "bars_sha256": "c" * 64, "source_mode": "public",
                   "execution_price": "100", "fill_assumption":
                   "closed_candle_close_no_slippage"},
        "strategy": {"id": "momentum-v1", "type": "momentum", "lookback": 3,
                     "side": "BUY", "momentum_bps": "12.5"},
        "workflow": {"risk": {"approved_for_paper": True,
                              "reason": "approved_for_simulation_only"},
                     "paper_order_intent": {"quantity": 0.001,
                                            "reference_price": 100.0}},
        "order": {"client_order_id": "pipeline-abc", "quantity": "0.001",
                  "price": "100", "status": "filled"},
        "live_trading_authorized": False,
    }


def test_attach_lineage_builds_verified_chain_idempotently():
    out = paper_lineage.attach_lineage(_paper_result())
    assert out["lineage"]["verified"] is True
    verdict = lineage.verify_chain(out["lineage"]["chain"])
    assert verdict["pass"]
    assert verdict["head_hash"] == out["lineage"]["head_hash"]
    # Replay (volatile status change) reproduces the identical chain.
    replay = copy.deepcopy(out)
    replay["order"]["status"] = "idempotent_replay"
    assert paper_lineage.attach_lineage(replay)["lineage"]["head_hash"] == \
        out["lineage"]["head_hash"]
    # Blocked receipt later superseded by a fill: order fields appear,
    # chain (bound to workflow intent) must still verify identically.
    blocked = _paper_result()
    blocked["order"] = {"client_order_id": "pipeline-abc",
                        "status": "not_submitted"}
    blocked = paper_lineage.attach_lineage(blocked)
    filled = copy.deepcopy(blocked)
    filled["order"] = {"client_order_id": "pipeline-abc",
                       "quantity": "0.001", "price": "100",
                       "status": "filled"}
    assert paper_lineage.attach_lineage(filled)["lineage"]["head_hash"] == \
        blocked["lineage"]["head_hash"]


def test_attach_lineage_fails_closed():
    broken = _paper_result()
    del broken["market"]["bars_sha256"]
    with pytest.raises(ValueError):
        paper_lineage.attach_lineage(broken)
    tampered = paper_lineage.attach_lineage(_paper_result())
    tampered["strategy"]["side"] = "SELL"  # rewrite after lineage attached
    with pytest.raises(ValueError):
        paper_lineage.attach_lineage(tampered)


def _receipt_result():
    # Shape produced by paper_receipt_execution.execute_receipted_observation
    # and passed through paper_pipeline._account_result: no market/strategy.
    return {
        "schema": "osiris.receipt-paper-execution.v1",
        "pipeline_run_id": "receipt-paper-abc",
        "trace_id": "receipt-paper-abc",
        "strategy_id": "momentum-v1",
        "receipt": {"event_id": "evt-1", "sender_peer_id": "sender"},
        "observation_provenance": {
            "dataset": "p2p-observations", "record_key": "k1",
            "source": "p2p:coinbase", "provider": "coinbase",
            "event_time": "2026-12-22T00:00:00+00:00",
            "available_at": "2026-12-22T00:00:30+00:00",
            "payload_sha256": "d" * 64},
        "workflow": {"risk": {"approved_for_paper": True,
                              "reason": "approved_for_simulation_only"},
                     "paper_order_intent": {
                         "symbol": "BTC-USD", "side": "BUY",
                         "quantity": 0.001, "reference_price": 100.0,
                         "status": "PAPER_INTENT_APPROVED"}},
        "order": {"client_order_id": "receipt-paper-abc",
                  "quantity": "0.001", "price": "100", "status": "filled"},
        "replayed": False,
        "decision_time": "2026-12-22T00:01:00+00:00",
        "source_mode": "synthetic",
        "live_execution": False, "mode": "paper_only",
    }


def test_attach_lineage_receipt_schema_verified_and_replay_stable():
    out = paper_lineage.attach_lineage(_receipt_result())
    assert out["lineage"]["verified"] is True
    assert out["lineage"]["live_trading_authorized"] is False
    verdict = lineage.verify_chain(out["lineage"]["chain"])
    assert verdict["pass"]
    assert verdict["head_hash"] == out["lineage"]["head_hash"]
    # Replay with volatile order status reproduces the identical head.
    replay = copy.deepcopy(out)
    replay["order"]["status"] = "idempotent_replay"
    replay["replayed"] = True
    assert paper_lineage.attach_lineage(replay)["lineage"]["head_hash"] == \
        out["lineage"]["head_hash"]
    # Rewriting provenance after lineage attached is a mismatch.
    tampered = copy.deepcopy(out)
    tampered["observation_provenance"]["payload_sha256"] = "e" * 64
    with pytest.raises(ValueError):
        paper_lineage.attach_lineage(tampered)


def test_attach_lineage_receipt_schema_fails_closed():
    for mutate in (
            lambda r: r.pop("observation_provenance"),
            lambda r: r.pop("receipt"),
            lambda r: r["observation_provenance"].pop("payload_sha256"),
            lambda r: r["workflow"].pop("paper_order_intent")):
        broken = _receipt_result()
        mutate(broken)
        with pytest.raises(ValueError):
            paper_lineage.attach_lineage(broken)
