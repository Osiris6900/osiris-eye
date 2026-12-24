"""#415 Distributed-training orchestration primitive (synthetic workers only).

Deterministic planning/accounting over caller-declared *synthetic* workers:
no fleet is provisioned, no network or cloud spend occurs, and a worker not
explicitly marked synthetic is refused (a real fleet needs separate owner
approval and budget).  Provides:

* hard caps on workers/steps/compute/cost units/restarts — a plan whose
  declared totals exceed any cap is rejected whole, never trimmed;
* deterministic shard assignment and checkpoint identity (hash of config +
  step + parent checkpoint), so recovery can prove which checkpoint it
  resumed from;
* a fault-recovery state machine: worker failure may enter ``recovering``
  only from a recorded checkpoint and only while restart budget remains,
  otherwise the run is ``failed`` (fail-closed, no silent restart loop).
"""
import math
from typing import Dict, Optional

from .lineage import feature_hash

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



HARD_CAPS = {"max_workers": 64, "max_steps": 1_000_000,
             "max_compute_units": 10**12, "max_cost_units": 10**12,
             "max_restarts": 16}

STATES = ("pending", "running", "checkpointed", "recovering",
          "completed", "failed", "aborted")
TERMINAL = ("completed", "failed", "aborted")
# event -> {from_state: to_state}; worker_failure/recover are budget-gated
# in transition() and therefore handled separately.
_TRANSITIONS = {
    "start": {"pending": "running"},
    "checkpoint": {"running": "checkpointed", "recovering": "checkpointed"},
    "resume": {"checkpointed": "running"},
    "complete": {"running": "completed", "checkpointed": "completed"},
    "abort": {"pending": "aborted", "running": "aborted",
              "checkpointed": "aborted", "recovering": "aborted"},
    "fail": {"pending": "failed", "running": "failed",
             "checkpointed": "failed", "recovering": "failed"},
}


def _fail(reason, **extra):
    return {"pass": False, "reason": reason, "live_execution": False,
            "live_trading_authorized": False, **extra}


def _positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _nonnegative_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and _finite(value) and value >= 0)


def validate_limits(limits) -> Optional[str]:
    """Return a rejection reason, or None if limits are within hard caps."""
    if not isinstance(limits, dict):
        return "limits_required"
    for name, cap in HARD_CAPS.items():
        value = limits.get(name)
        if not _positive_int(value) and not (name == "max_restarts"
                                             and value == 0):
            return f"invalid_{name}"
        if value > cap:
            return f"{name}_exceeds_hard_cap"
    return None


def checkpoint_id(config, step, parent_id=None) -> str:
    """Deterministic checkpoint identity bound to config, step and parent."""
    if not isinstance(config, dict) or not config:
        raise ValueError("config required")
    if not _positive_int(step):
        raise ValueError("step must be a positive int")
    if parent_id is not None and not (isinstance(parent_id, str)
                                      and len(parent_id) == 64):
        raise ValueError("parent_id must be a checkpoint hash or None")
    return feature_hash(f"distributed-checkpoint-step-{step}",
                        {"config": config, "step": step,
                         "parent_id": parent_id},
                        "distributed-checkpoint-v1")


def verify_checkpoint_chain(config, checkpoints) -> Dict:
    """Recompute every checkpoint id; steps must strictly increase and each
    parent must be the previous checkpoint (genesis parent is None)."""
    if not isinstance(checkpoints, (list, tuple)) or not checkpoints:
        return _fail("checkpoints_required")
    parent_id, previous_step = None, 0
    for entry in checkpoints:
        if not isinstance(entry, dict):
            return _fail("malformed_checkpoint")
        step = entry.get("step")
        if not _positive_int(step) or step <= previous_step:
            return _fail("checkpoint_steps_not_increasing")
        if entry.get("parent_id") != parent_id:
            return _fail("checkpoint_parent_mismatch", step=step)
        try:
            expected = checkpoint_id(config, step, parent_id)
        except ValueError as exc:
            return _fail(str(exc), step=step)
        if entry.get("id") != expected:
            return _fail("checkpoint_id_mismatch", step=step)
        parent_id, previous_step = expected, step
    return {"pass": True, "reason": "ok", "head_checkpoint_id": parent_id,
            "checkpoints": len(checkpoints), "live_execution": False,
            "live_trading_authorized": False}


def plan_run(config, workers, *, steps, limits) -> Dict:
    """Plan a synthetic distributed run under hard compute/cost limits.

    ``workers``: [{id, synthetic: True, compute_units_per_step,
    cost_units_per_step}].  Totals are steps x per-step sums; exceeding any
    limit rejects the whole plan with the offending total named.
    """
    reason = validate_limits(limits)
    if reason:
        return _fail(reason)
    if not isinstance(config, dict) or not config:
        return _fail("config_required")
    if not _positive_int(steps):
        return _fail("invalid_steps")
    if steps > limits["max_steps"]:
        return _fail("steps_exceed_limit", steps=steps,
                     max_steps=limits["max_steps"])
    if not isinstance(workers, (list, tuple)) or not workers:
        return _fail("workers_required")
    if len(workers) > limits["max_workers"]:
        return _fail("workers_exceed_limit", workers=len(workers),
                     max_workers=limits["max_workers"])
    seen, normalized = set(), []
    for worker in workers:
        if not isinstance(worker, dict):
            return _fail("malformed_worker")
        wid = worker.get("id")
        if not isinstance(wid, str) or not wid.strip() or wid in seen:
            return _fail("invalid_or_duplicate_worker_id")
        if worker.get("synthetic") is not True:
            return _fail("non_synthetic_worker_refused", worker=wid)
        for field in ("compute_units_per_step", "cost_units_per_step"):
            if not _nonnegative_number(worker.get(field)):
                return _fail(f"invalid_{field}", worker=wid)
        seen.add(wid)
        normalized.append({"id": wid,
                           "compute_units_per_step":
                               float(worker["compute_units_per_step"]),
                           "cost_units_per_step":
                               float(worker["cost_units_per_step"])})
    normalized.sort(key=lambda w: w["id"])  # deterministic shard order
    total_compute = steps * sum(w["compute_units_per_step"]
                                for w in normalized)
    total_cost = steps * sum(w["cost_units_per_step"] for w in normalized)
    if total_compute > limits["max_compute_units"]:
        return _fail("compute_exceeds_limit", total_compute_units=total_compute,
                     max_compute_units=limits["max_compute_units"])
    if total_cost > limits["max_cost_units"]:
        return _fail("cost_exceeds_limit", total_cost_units=total_cost,
                     max_cost_units=limits["max_cost_units"])
    shards = [{"worker": w["id"], "shard": index}
              for index, w in enumerate(normalized)]
    try:
        genesis = checkpoint_id(config, steps, None)
    except ValueError as exc:
        return _fail(str(exc))
    return {"pass": True, "reason": "ok", "synthetic_only": True,
            "steps": steps, "shards": shards,
            "total_compute_units": total_compute,
            "total_cost_units": total_cost,
            "final_checkpoint_id": genesis,
            "limits": dict(limits),
            "live_execution": False, "live_trading_authorized": False}


def transition(state, event, *, restarts_used=0, max_restarts=0,
               checkpoint=None) -> Dict:
    """Fault-recovery state machine.  Illegal events leave state unchanged
    and fail; recovery requires a checkpoint hash and restart budget."""
    def out(ok, new_state, reason, restarts=restarts_used):
        return {"pass": ok, "state": new_state, "reason": reason,
                "restarts_used": restarts, "live_execution": False,
                "live_trading_authorized": False}

    if state not in STATES:
        return out(False, state, "unknown_state")
    if not _positive_int(max_restarts) and max_restarts != 0:
        return out(False, state, "invalid_max_restarts")
    if not isinstance(restarts_used, int) \
            or isinstance(restarts_used, bool) or restarts_used < 0:
        return out(False, state, "invalid_restarts_used")
    if state in TERMINAL:
        return out(False, state, "terminal_state")
    if event == "worker_failure":
        if state not in ("running", "checkpointed"):
            return out(False, state, "illegal_transition")
        if not (isinstance(checkpoint, str) and len(checkpoint) == 64):
            return out(True, "failed", "worker_failure_without_checkpoint")
        if restarts_used >= max_restarts:
            return out(True, "failed", "restart_budget_exhausted")
        return out(True, "recovering", "recovering_from_checkpoint")
    if event == "recover":
        if state != "recovering":
            return out(False, state, "illegal_transition")
        if restarts_used >= max_restarts:
            return out(True, "failed", "restart_budget_exhausted")
        return out(True, "running", "recovered",
                   restarts=restarts_used + 1)
    target = _TRANSITIONS.get(event, {}).get(state)
    if target is None:
        return out(False, state, "illegal_transition")
    return out(True, target, "ok")
