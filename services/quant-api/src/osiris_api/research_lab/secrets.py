"""#374 Secrets + key management — presence only, NEVER returns value."""
from typing import Dict
def audit(env, required) -> Dict:
    present = [k for k in required if env.get(k)]
    missing = [k for k in required if not env.get(k)]
    return {"present": present, "missing": missing,
            "fail_closed": bool(missing), "values_redacted": True}
