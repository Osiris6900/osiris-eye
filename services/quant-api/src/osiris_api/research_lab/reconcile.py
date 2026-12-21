"""#397 cross-node state reconciliation + replay guard (deterministic)."""
from typing import Dict, Set


def diff(a: Dict, b: Dict) -> Dict:
    if not isinstance(a, dict) or not isinstance(b, dict):
        raise ValueError("states must be dicts")
    keys = set(a) | set(b)
    only_a = sorted(str(k) for k in keys if k not in b)
    only_b = sorted(str(k) for k in keys if k not in a)
    conflict = sorted(str(k) for k in keys if k in a and k in b and a[k] != b[k])
    return {"only_a": only_a, "only_b": only_b, "conflict": conflict,
            "converged": not (only_a or only_b or conflict),
            "keys_compared": len(keys), "research_primitive": True,
            "live_trading_authorized": False}


class ReplayGuard:
    """Idempotent-replay guard: each message id is admitted at most once."""

    def __init__(self) -> None:
        self.seen: Set[str] = set()

    def admit(self, msg_id: str) -> bool:
        if not isinstance(msg_id, str) or not msg_id or len(msg_id) > 128:
            raise ValueError("invalid message id")
        if msg_id in self.seen:
            return False
        self.seen.add(msg_id)
        return True
