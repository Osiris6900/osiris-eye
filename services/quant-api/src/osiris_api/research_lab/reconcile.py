"""#397 cross-node state reconciliation + replay guard (deterministic)."""
from typing import Dict, Set
def diff(a: Dict, b: Dict) -> Dict:
    keys = set(a) | set(b)
    return {"only_a": sorted(k for k in keys if k not in b),
            "only_b": sorted(k for k in keys if k not in a),
            "conflict": sorted(k for k in keys if k in a and k in b and a[k] != b[k]),
            "research_primitive": True}
class ReplayGuard:
    def __init__(self) -> None: self.seen: Set[str] = set()
    def admit(self, msg_id: str) -> bool:
        if not msg_id or len(msg_id) > 128: raise ValueError("invalid message id")
        if msg_id in self.seen: return False
        self.seen.add(msg_id); return True
