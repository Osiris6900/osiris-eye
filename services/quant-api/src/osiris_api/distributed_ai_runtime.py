"""System 56: distributed-AI training runtime, honestly local.

A real training loop -- sharded gradient computation across worker
threads, coordinator averaging (FedAvg-style), per-round checkpoints
with a hash chain, worker-failure injection, and recovery from the
last verified checkpoint under a restart budget -- executed entirely
on this one host.  It is labelled exactly that way in every result:
``execution_scope="local_single_host_threads"``, ``distributed=False``,
``network_used=False``.  No fleet is provisioned, no peer is contacted,
and no result here is evidence of multi-host training; that needs a
genuine second host, which this module does not fabricate.

Model: linear regression trained by full-batch gradient descent.
Data is caller-supplied numeric rows, or deterministic synthetic rows
generated from an explicit seed and labelled ``synthetic_data=True``.
Fail closed: caps on workers/rounds/dimension/samples, non-finite
values, and checkpoint-hash mismatches reject the run whole; a worker
failure with no checkpoint or no restart budget fails the run rather
than silently restarting.  Paper-only; nothing is deployed.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Mapping, Sequence
from typing import Any

SYSTEM_ID = 56
MAX_WORKERS = 16
MAX_ROUNDS = 200
MAX_DIMENSION = 64
MAX_SAMPLES = 10_000


class TrainingRejected(ValueError):
    """Run configuration or checkpoint cannot be admitted."""


class _WorkerFailure(RuntimeError):
    pass


def _int_in(value: object, field: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or not low <= value <= high:
        raise TrainingRejected(f"invalid_{field}")
    return value


def _finite(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        raise TrainingRejected(f"invalid_{field}")
    return float(value)


def _checkpoint_hash(round_no: int, weights: Sequence[float],
                     parent_hash: str | None) -> str:
    body = {"round": round_no,
            "weights": [round(w, 12) for w in weights],
            "parent": parent_hash}
    return hashlib.sha256(json.dumps(
        body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _loss(weights: Sequence[float], rows: Sequence[Sequence[float]],
          targets: Sequence[float]) -> float:
    if not rows:
        raise TrainingRejected("empty_shard")
    total = 0.0
    for row, target in zip(rows, targets):
        pred = sum(w * x for w, x in zip(weights, row))
        total += (pred - target) ** 2
    return total / len(rows)


def _gradient(weights: Sequence[float], rows: Sequence[Sequence[float]],
              targets: Sequence[float]) -> list[float]:
    grad = [0.0] * len(weights)
    for row, target in zip(rows, targets):
        error = sum(w * x for w, x in zip(weights, row)) - target
        for j, x in enumerate(row):
            grad[j] += 2.0 * error * x
    return [g / len(rows) for g in grad]


def _validate_rows(rows: Any, targets: Any) -> tuple[list, list, int]:
    if not isinstance(rows, list) or not rows or len(rows) > MAX_SAMPLES:
        raise TrainingRejected("invalid_rows")
    if not isinstance(targets, list) or len(targets) != len(rows):
        raise TrainingRejected("invalid_targets")
    dimension = None
    clean_rows = []
    for row in rows:
        if not isinstance(row, list) or not row \
                or len(row) > MAX_DIMENSION:
            raise TrainingRejected("invalid_row")
        if dimension is None:
            dimension = len(row)
        elif len(row) != dimension:
            raise TrainingRejected("ragged_rows")
        clean_rows.append([_finite(v, "feature") for v in row])
    clean_targets = [_finite(v, "target") for v in targets]
    return clean_rows, clean_targets, dimension or 0


def _synthetic_rows(seed: int, samples: int, dimension: int
                    ) -> tuple[list, list]:
    rng = random.Random(seed)
    true_weights = [rng.uniform(-2.0, 2.0) for _ in range(dimension)]
    rows, targets = [], []
    for _ in range(samples):
        row = [rng.uniform(-1.0, 1.0) for _ in range(dimension)]
        rows.append(row)
        targets.append(sum(w * x for w, x in zip(true_weights, row))
                       + rng.uniform(-0.01, 0.01))
    return rows, targets


def run_local_training(config: Mapping[str, Any]) -> dict[str, Any]:
    """Run one local sharded training job; see module docstring labels.

    Config: {workers, rounds, learning_rate, max_restarts,
    rows+targets | synthetic:{seed,samples,dimension},
    fail_worker_at_round? (1-based round whose first worker attempt
    fails, to exercise recovery), resume_from? (checkpoint dict)}.
    """
    if not isinstance(config, Mapping):
        raise TrainingRejected("config_required")
    allowed = {"workers", "rounds", "learning_rate", "max_restarts",
               "rows", "targets", "synthetic", "fail_worker_at_round",
               "resume_from"}
    if set(config) - allowed:
        raise TrainingRejected("unknown_config_field")
    workers = _int_in(config.get("workers"), "workers", 1, MAX_WORKERS)
    rounds = _int_in(config.get("rounds"), "rounds", 1, MAX_ROUNDS)
    max_restarts = _int_in(config.get("max_restarts", 0), "max_restarts",
                           0, 16)
    lr = _finite(config.get("learning_rate"), "learning_rate")
    if not 0 < lr <= 1.0:
        raise TrainingRejected("invalid_learning_rate")
    fail_at = config.get("fail_worker_at_round")
    if fail_at is not None:
        fail_at = _int_in(fail_at, "fail_worker_at_round", 1, rounds)

    synthetic = config.get("synthetic")
    if synthetic is not None:
        if "rows" in config or "targets" in config \
                or not isinstance(synthetic, Mapping) \
                or set(synthetic) != {"seed", "samples", "dimension"}:
            raise TrainingRejected("invalid_synthetic")
        seed = _int_in(synthetic["seed"], "seed", -(2**31), 2**31 - 1)
        samples = _int_in(synthetic["samples"], "samples", workers,
                          MAX_SAMPLES)
        dimension = _int_in(synthetic["dimension"], "dimension", 1,
                            MAX_DIMENSION)
        rows, targets = _synthetic_rows(seed, samples, dimension)
        synthetic_data = True
    else:
        rows, targets, dimension = _validate_rows(
            config.get("rows"), config.get("targets"))
        if len(rows) < workers:
            raise TrainingRejected("fewer_rows_than_workers")
        synthetic_data = False

    weights = [0.0] * dimension
    start_round = 0
    parent_hash: str | None = None
    resume = config.get("resume_from")
    if resume is not None:
        if not isinstance(resume, Mapping) or set(resume) != {
                "round", "weights", "parent_hash", "checkpoint_hash"}:
            raise TrainingRejected("invalid_resume_checkpoint")
        start_round = _int_in(resume["round"], "resume_round", 0, rounds)
        raw_weights = resume["weights"]
        if not isinstance(raw_weights, list) \
                or len(raw_weights) != dimension:
            raise TrainingRejected("invalid_resume_weights")
        weights = [_finite(w, "resume_weight") for w in raw_weights]
        parent_hash = resume["parent_hash"]
        if parent_hash is not None and not (
                isinstance(parent_hash, str) and len(parent_hash) == 64):
            raise TrainingRejected("invalid_resume_parent")
        if resume["checkpoint_hash"] != _checkpoint_hash(
                start_round, weights, parent_hash):
            raise TrainingRejected("resume_checkpoint_hash_mismatch")

    shards = [list(range(i, len(rows), workers)) for i in range(workers)]
    initial_loss = _loss(weights, rows, targets)
    checkpoints: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    restarts_used = 0
    failed: str | None = None
    lock = threading.Lock()
    fail_consumed = {"done": False}

    def worker_gradient(worker: int, round_no: int,
                        current: list[float]) -> list[float]:
        if fail_at == round_no and worker == 0:
            with lock:
                if not fail_consumed["done"]:
                    fail_consumed["done"] = True
                    raise _WorkerFailure("injected_worker_failure")
        idx = shards[worker]
        return _gradient(current, [rows[i] for i in idx],
                         [targets[i] for i in idx])

    for round_no in range(start_round + 1, rounds + 1):
        while True:
            try:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    gradients = list(pool.map(
                        lambda w, r=round_no, cur=weights: worker_gradient(w, r, cur),
                        range(workers)))
                break
            except _WorkerFailure:
                if not checkpoints and start_round == 0:
                    failed = "worker_failure_without_checkpoint"
                    events.append({"round": round_no,
                                   "event": "worker_failure",
                                   "recovery": "none_no_checkpoint"})
                    break
                if restarts_used >= max_restarts:
                    failed = "restart_budget_exhausted"
                    events.append({"round": round_no,
                                   "event": "worker_failure",
                                   "recovery": "none_budget_exhausted"})
                    break
                restarts_used += 1
                events.append({"round": round_no,
                               "event": "worker_failure",
                               "recovery": "restarted_from_checkpoint",
                               "checkpoint_round":
                                   checkpoints[-1]["round"]
                                   if checkpoints else start_round,
                               "restarts_used": restarts_used})
                # Weights already equal the last checkpoint's weights:
                # the failed round applied no update (all-or-nothing).
        if failed:
            break
        averaged = [sum(g[j] for g in gradients) / workers
                    for j in range(dimension)]
        weights = [w - lr * g for w, g in zip(weights, averaged)]
        if not all(math.isfinite(w) for w in weights):
            failed = "diverged_non_finite_weights"
            break
        digest = _checkpoint_hash(round_no, weights, parent_hash)
        checkpoints.append({"round": round_no, "weights": list(weights),
                            "parent_hash": parent_hash,
                            "checkpoint_hash": digest,
                            "loss": _loss(weights, rows, targets)})
        parent_hash = digest

    return {
        "system": SYSTEM_ID, "primitive": "local_training_runtime",
        "status": "failed" if failed else "completed",
        "failure_reason": failed,
        "execution_scope": "local_single_host_threads",
        "distributed": False, "network_used": False,
        "multi_host_evidence": False,
        "synthetic_data": synthetic_data,
        "workers": workers, "rounds_completed": len(checkpoints),
        "samples": len(rows), "dimension": dimension,
        "initial_loss": initial_loss,
        "final_loss": checkpoints[-1]["loss"] if checkpoints
        else initial_loss,
        "final_weights": list(weights),
        "checkpoints": checkpoints, "events": events,
        "restarts_used": restarts_used,
        "mode": "paper_only", "execution_enabled": False,
        "deployed": False, "live_trading_authorized": False,
    }
