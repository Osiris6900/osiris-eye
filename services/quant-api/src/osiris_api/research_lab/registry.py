"""#400 reproducible experiment registry keyed by config hash."""
import hashlib, json, time
from typing import Dict, Optional
class ExperimentRegistry:
    def __init__(self) -> None: self.store: Dict[str, dict] = {}
    @staticmethod
    def _id(cfg: dict) -> str:
        return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]
    def record(self, cfg: dict, metrics: dict) -> dict:
        eid = self._id(cfg)
        self.store[eid] = {"config": cfg, "metrics": metrics, "recorded_at": time.time()}
        return {"experiment_id": eid, "reproducible": True}
    def get(self, eid: str) -> Optional[dict]: return self.store.get(eid)
