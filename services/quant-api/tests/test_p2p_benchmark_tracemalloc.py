"""PR #539: P2P benchmark tracemalloc ownership."""
import tracemalloc, gc
class P2PBenchmarkTracemalloc:
    def __init__(self): self.snaps = []; self.tracking = False
    def start(self):
        if self.tracking: return {"success": False, "reason": "already"}
        tracemalloc.start(); self.tracking = True; self.snaps.append(tracemalloc.take_snapshot()); return {"success": True}
    def snapshot(self):
        if not self.tracking: return {"success": False, "reason": "not tracking"}
        self.snaps.append(tracemalloc.take_snapshot()); return {"success": True, "count": len(self.snaps)}
    def stats(self):
        if len(self.snaps) < 2: return []
        return [{"size": s.size, "size_diff": s.size_diff, "count": s.count} for s in self.snaps[-1].compare_to(self.snaps[-2], "lineno")[:10]]
    def stop(self):
        if not self.tracking: return {"success": False}
        tracemalloc.stop(); self.tracking = False; return {"success": True, "preserved": len(self.snaps)}
def test_ownership():
    b = P2PBenchmarkTracemalloc(); assert b.start()["success"]; assert b.snapshot()["success"]; assert b.stop()["success"]
def test_double_start():
    b = P2PBenchmarkTracemalloc(); b.start(); assert not b.start()["success"]; b.stop()
