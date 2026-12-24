"""#415 Lineage chain wiring for the paper execution paths.

Builds the hash-linked source->transformation->model->risk_decision->
paper_fill chain (``lineage.build_chain``) from an actual paper result
and verifies it before the result may be returned or persisted.  Two
result schemas reach ``paper_pipeline._account_result``: the keyless
candle pipeline (``osiris.paper_pipeline.v1``, market/strategy fields)
and receipt-gated execution (``osiris.receipt-paper-execution.v1``,
receipt/observation-provenance fields, no market/strategy).  Each gets
its own record builder; an unknown schema fails closed rather than
skipping lineage.  Missing/malformed fields raise (fail-closed: a
paper result without provable lineage is not returned), and a
pre-existing lineage whose head does not match the recomputed chain is
a mismatch, never silently overwritten.  Volatile order status is
excluded so idempotent replays reproduce the identical chain.
"""
import math
import re
from typing import Dict

from .lineage import build_chain, verify_chain


def _require(condition, field):
    if not condition:
        raise ValueError(f"paper_lineage_incomplete: {field}")


RECEIPT_SCHEMA = "osiris.receipt-paper-execution.v1"
PAPER_SCHEMA = "osiris.paper_pipeline.v1"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _require_sha256(value, field):
    # A 64-char string is not a digest: "z"*64 / uppercase spellings were
    # bound into the chain as if they were the bars/payload hash.
    _require(isinstance(value, str) and _SHA256_RE.fullmatch(value), field)


def _require_positive_number(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _require(False, field)
    try:
        number = float(value)
    except OverflowError:
        _require(False, field)
    _require(math.isfinite(number) and number > 0, field)


def _receipt_records(result) -> Dict:
    """Lineage records for a receipt-gated paper result.

    The source stage binds the verified delivery receipt and the stored
    observation provenance (provider + payload hash + event time); the
    fill stage binds the stable workflow intent, not the volatile order
    record, so a replay (or a blocked intent later superseded by a
    fill) reproduces the identical chain head.
    """
    receipt = result.get("receipt")
    provenance = result.get("observation_provenance")
    workflow = result.get("workflow")
    order = result.get("order")
    _require(isinstance(receipt, dict), "receipt")
    _require(isinstance(provenance, dict), "observation_provenance")
    _require(isinstance(workflow, dict), "workflow")
    _require(isinstance(order, dict), "order")
    run_id = result.get("pipeline_run_id")
    decision_time = result.get("decision_time")
    strategy_id = result.get("strategy_id")
    _require(isinstance(run_id, str) and bool(run_id.strip()),
             "pipeline_run_id")
    _require(isinstance(decision_time, str) and bool(decision_time.strip()),
             "decision_time")
    _require(isinstance(strategy_id, str) and bool(strategy_id.strip()),
             "strategy_id")
    event_id = receipt.get("event_id")
    _require(isinstance(event_id, str) and bool(event_id.strip()),
             "receipt.event_id")
    payload_hash = provenance.get("payload_sha256")
    _require_sha256(payload_hash, "observation_provenance.payload_sha256")
    provider = provenance.get("provider")
    _require(isinstance(provider, str) and bool(provider.strip()),
             "observation_provenance.provider")
    risk = workflow.get("risk") if isinstance(workflow.get("risk"), dict) \
        else {}
    intent = workflow.get("paper_order_intent") \
        if isinstance(workflow.get("paper_order_intent"), dict) else {}
    _require(isinstance(intent.get("symbol"), str)
             and bool(intent["symbol"].strip()),
             "workflow.paper_order_intent.symbol")
    _require(intent.get("side") in ("BUY", "SELL", "HOLD"),
             "workflow.paper_order_intent.side")
    _require_positive_number(intent.get("quantity"),
                             "workflow.paper_order_intent.quantity")
    _require_positive_number(intent.get("reference_price"),
                             "workflow.paper_order_intent.reference_price")
    return {
        "source": {
            "id": f"{provider}:{payload_hash}",
            "timestamp": provenance.get("event_time"),
            "provider": provider,
            "payload_sha256": payload_hash,
            "dataset": provenance.get("dataset"),
            "record_key": provenance.get("record_key"),
            "receipt_event_id": event_id,
            "source_mode": result.get("source_mode"),
        },
        "transformation": {
            "version": "receipt-observation-normalization-v1",
            "timestamp": decision_time,
            "dataset": provenance.get("dataset"),
            "record_key": provenance.get("record_key"),
        },
        "model": {
            "version": strategy_id,
            "timestamp": decision_time,
            "symbol": intent.get("symbol"),
            "side": intent.get("side"),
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
            "symbol": intent.get("symbol"),
            "side": intent.get("side"),
            "quantity": intent.get("quantity"),
            "reference_price": intent.get("reference_price"),
            "execution_price": intent.get("reference_price"),
            "intent_status": intent.get("status"),
            "fill_assumption": "receipt_paper_intent_reference_price",
        },
    }


def records_from_result(result) -> Dict:
    _require(isinstance(result, dict), "result")
    schema = result.get("schema")
    if schema == RECEIPT_SCHEMA:
        return _receipt_records(result)
    # Absent schema is the pre-schema recorded-run shape; a present but
    # unknown schema must not be laundered through the candle builder.
    _require(schema is None or schema == PAPER_SCHEMA, "schema")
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
    _require_sha256(bars_hash, "market.bars_sha256")
    _require(isinstance(result.get("symbol"), str)
             and bool(result["symbol"].strip()), "symbol")
    _require(isinstance(strategy.get("id"), str)
             and bool(strategy["id"].strip()), "strategy.id")
    _require(strategy.get("side") in ("BUY", "SELL", "HOLD"),
             "strategy.side")
    risk = workflow.get("risk") if isinstance(workflow.get("risk"), dict) \
        else {}
    # Bind the fill stage to the stable workflow intent, not the order
    # record: a blocked receipt can later be superseded by another
    # worker's fill for the same candle, which legitimately changes the
    # order's quantity/price fields but never the intent.
    intent = workflow.get("paper_order_intent") \
        if isinstance(workflow.get("paper_order_intent"), dict) else {}
    _require_positive_number(intent.get("quantity"),
                             "workflow.paper_order_intent.quantity")
    _require_positive_number(intent.get("reference_price"),
                             "workflow.paper_order_intent.reference_price")
    # #412: when the run carries feed provenance, bind its licence
    # labelling into the hash chain so it cannot be upgraded after the
    # fact. Absent on pre-provenance recorded runs: omitted (not
    # defaulted) so their saved lineage head still verifies on replay.
    feed_provenance = market.get("feed_provenance")
    # Present-but-malformed provenance was silently omitted, dropping the
    # licence labelling from the chain instead of failing closed.
    _require(feed_provenance is None
             or isinstance(feed_provenance, dict), "market.feed_provenance")
    if isinstance(feed_provenance, dict):
        for flag in ("licensed", "relay_to_peers_authorized"):
            _require(feed_provenance.get(flag) is None
                     or isinstance(feed_provenance.get(flag), bool),
                     f"market.feed_provenance.{flag}")
    source = {
        "id": f"{result.get('provider', 'unknown')}:{bars_hash}",
        "timestamp": market.get("observed_at"),
        "symbol": result.get("symbol"),
        "bars_sha256": bars_hash,
        "source_mode": market.get("source_mode"),
    }
    if isinstance(feed_provenance, dict):
        source.update({
            "feed_access": feed_provenance.get("access"),
            "feed_licensed": feed_provenance.get("licensed"),
            "feed_relay_to_peers_authorized":
                feed_provenance.get("relay_to_peers_authorized"),
        })
    return {
        "source": source,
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
