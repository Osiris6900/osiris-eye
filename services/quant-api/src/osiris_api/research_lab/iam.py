"""#373 Identity & access management — fail-closed on ungranted role."""
from typing import Dict
def can(grants, required: str) -> Dict:
    allowed = required in (grants or [])
    return {"granted": allowed, "role": required,
            "fail_closed": not allowed, "live_execution": False}
