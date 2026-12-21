"""#415 Lineage chain wiring for the paper-pipeline path.

Builds the hash-linked source->transformation->model->risk_decision->
paper_fill chain (``lineage.build_chain``) from an actual
``paper_pipeline.run_paper_pipeline`` result and verifies it before the
result may be returned or persisted.  Missing/malformed fields raise
(fail-closed: a paper result without provable lineage is not returned),
and a pre-existing lineage whose head does not match the recomputed
chain is a mismatch, never silently overwritten.  Volatile order status
is excluded so idempotent replays reproduce the identical chain.
"""
from typing import Dict

from .lineage import build_chain, verify_chain


def _require(condition, field):
    if not condition:
        raise ValueError(f"paper_lineage_incomplete: {field}")


def records_from_result(result) -> Dict:
    _require(isinstance(result, dict), "result")
    market = result.get("market")
    strategy = result.get("strategy")
    workflow = result.get("workflow")
    order = result.get("order")
    _require(isinstance(market, dict), "market")
    _require(isinstance(strategy, dict), "strategy")
    _require(isinstance(workflow, dict), "workflow")
    _require(isinstance(order, dict), "order")
    run_id = result.get("pipeline_run_id")
    decision_time = result.get("decision_time")
    _require(isinstance(run_id, str) and bool(run_id.strip()),
             "pipeline_run_id")
    _require(isinstance(decision_time, str) and bool(decision_time.strip()),
             "decision_time")
    bars_hash = market.get("bars_sha256")
    _require(isinstance(bars_hash, str) and len(bars_hash) == 64,
             "market.bars_sha256")
    risk = workflow.get("risk") if isinstance(workflow.get("risk"), dict) \
        else {}
    # Bind the fill stage to the stable workflow intent, not the order
    # record: a blocked receipt can later be superseded by another
    # worker's fill for the same candle, which legitimately changes the
    # order's quantity/price fields but never the intent.
    intent = workflow.get("paper_order_intent") \
        if isinstance(workflow.get("paper_order_intent"), dict) else {}
    return {
        "source": {
            "id": f"{result.get('provider', 'unknown')}:{bars_hash}",
            "timestamp": market.get("observed_at"),
            "symbol": result.get("symbol"),
            "bars_sha256": bars_hash,
            "source_mode": market.get("source_mode"),
        },
        "transformation": {
            "version": f"momentum-features-lookback-{strategy.get('lookback')}",
            "timestamp": decision_time,
            "lookback": strategy.get("lookback"),
        },
        "model": {
            "version": strategy.get("id"),
            "timestamp": decision_time,
            "type": strategy.get("type"),
            "side": strategy.get("side"),
            "momentum_bps": strategy.get("momentum_bps"),
        },
        "risk_decision": {
            "id": f"{run_id}:risk",
            "timestamp": decision_time,
            "approved_for_paper": risk.get("approved_for_paper"),
            "reason": risk.get("reason"),
        },
        "paper_fill": {
            "id": run_id,
            "timestamp": decision_time,
            "symbol": result.get("symbol"),
            "side": strategy.get("side"),
            "quantity": intent.get("quantity"),
            "reference_price": intent.get("reference_price"),
            "execution_price": market.get("execution_price"),
            "fill_assumption": market.get("fill_assumption"),
        },
    }


def attach_lineage(result) -> Dict:
    """Return ``result`` with a verified lineage chain attached.

    Raises ValueError on incomplete fields, an unverifiable chain, or a
    pre-existing lineage that does not match the recomputed head.
    """
    built = build_chain(records_from_result(result))
    verdict = verify_chain(built["chain"])
    if not verdict["pass"]:
        raise ValueError(f"paper_lineage_unverifiable: {verdict['reason']}")
    existing = result.get("lineage")
    if existing is not None:
        if not isinstance(existing, dict) \
                or existing.get("head_hash") != built["head_hash"]:
            raise ValueError("paper_lineage_mismatch")
        return result
    return {**result, "lineage": {
        "chain": built["chain"], "head_hash": built["head_hash"],
        "verified": True, "live_execution": False,
        "live_trading_authorized": False}}
