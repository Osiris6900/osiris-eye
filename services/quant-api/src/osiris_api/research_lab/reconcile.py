"""#397 cross-node state reconciliation + replay guard (deterministic).

States are JSON values exchanged between nodes, so comparison is strict:
``1``, ``1.0`` and ``True`` are three different states, non-finite floats
and non-string keys are rejected rather than hashed as if canonical, and
structure size/depth are bounded. A loose ``==`` comparison reported
``{"a": 1}`` and ``{"a": True}`` as converged.
"""
import json
import math
import threading
from typing import Dict, Set

_MAX_DEPTH = 32
_MAX_NODES = 200_000
_DEFAULT_REPLAY_CAPACITY = 100_000


def _validate_state(state: Dict) -> None:
    if not isinstance(state, dict):
        raise ValueError("states must be dicts")
    pending, visited = [(state, 0)], 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if depth > _MAX_DEPTH or visited > _MAX_NODES:
            raise ValueError("state_structure_limit")
        if isinstance(node, dict):
            if any(not isinstance(key, str) for key in node):
                raise ValueError("state_string_keys_required")
            pending.extend((item, depth + 1) for item in node.values())
        elif isinstance(node, list):
            pending.extend((item, depth + 1) for item in node)
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise ValueError("state_non_finite_number")
        elif type(node) is int and node.bit_length() > 4096:
            # Canonical JSON encoding of a huge int crashes on the
            # int-to-string digit limit; reject it as invalid state.
            raise ValueError("state_integer_too_large")
        elif type(node) not in (str, int, bool, type(None)):
            raise ValueError("state_json_values_required")


def _canonical(value: object) -> str:
    # Type-sensitive: 1, 1.0, True and -0.0 all encode differently.
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def diff(a: Dict, b: Dict) -> Dict:
    _validate_state(a)
    _validate_state(b)
    keys = set(a) | set(b)
    only_a = sorted(k for k in keys if k not in b)
    only_b = sorted(k for k in keys if k not in a)
    conflict = sorted(k for k in keys
                      if k in a and k in b and _canonical(a[k]) != _canonical(b[k]))
    return {"only_a": only_a, "only_b": only_b, "conflict": conflict,
            "converged": not (only_a or only_b or conflict),
            "keys_compared": len(keys), "research_primitive": True,
            "live_trading_authorized": False}


class ReplayGuard:
    """Idempotent-replay guard: each message id is admitted at most once.

    Admission is atomic across threads and capacity-bounded: when full, a
    new id fails closed instead of evicting an old id and re-admitting its
    replay. This in-memory guard does not survive restart on its own;
    the production router wraps it in durable_store.DurableReplayGuard
    (SQLite) when OSIRIS_RESEARCH_LAB_DB_PATH is configured.
    """

    def __init__(self, capacity: int = _DEFAULT_REPLAY_CAPACITY) -> None:
        if type(capacity) is not int or capacity < 1:
            raise ValueError("invalid replay guard capacity")
        self.capacity = capacity
        self.seen: Set[str] = set()
        self._lock = threading.Lock()

    def admit(self, msg_id: str) -> bool:
        if (not isinstance(msg_id, str) or not msg_id
                or msg_id != msg_id.strip() or len(msg_id) > 128):
            raise ValueError("invalid message id")
        with self._lock:
            if msg_id in self.seen:
                return False
            if len(self.seen) >= self.capacity:
                raise ValueError("replay_guard_full")
            self.seen.add(msg_id)
            return True
