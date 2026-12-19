"""#400 Production experiment registry with persistence."""
import json, hashlib, os, time
from pathlib import Path
class ProductionExperimentRegistry:
    def __init__(self, path: str = None):
        self.path = Path(path or os.getenv("OSIRIS_EXPERIMENT_DB", "./experiments.json"))
        self.store = json.loads(self.path.read_text()) if self.path.exists() else {}
    def record(self, cfg: dict, metrics: dict, operator: str) -> dict:
        eid = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]
        self.store[eid] = {"config": cfg, "metrics": metrics, "operator": operator, "recorded_at": time.time()}
        self.path.write_text(json.dumps(self.store, indent=2))
        return {"experiment_id": eid, "reproducible": True, "persisted": True}
    def get(self, eid: str): return self.store.get(eid)
    def list(self): return list(self.store.keys())
