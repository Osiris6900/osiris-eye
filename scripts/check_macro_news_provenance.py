#!/usr/bin/env python3
"""Admit a macro or news capture file, or refuse it.

One JSON object or a non-empty array. ``--now`` is required so the check does
not depend on the wall clock. A passing file is not T09 or T10 acceptance and
is not a vendor capture by itself. Synthetic stand-ins are rejected by shape.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.point_in_time_provenance import (  # noqa: E402
    ProvenanceRejected,
    admit_point_in_time_batch,
    admit_point_in_time_record,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    parser.add_argument("--now", required=True)
    args = parser.parse_args()
    try:
        now = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
        loaded = json.loads(args.record.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            result = admit_point_in_time_batch(loaded, now=now)
        else:
            result = admit_point_in_time_record(loaded, now=now)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, json.JSONDecodeError, ProvenanceRejected, ValueError) as exc:
        print(json.dumps({
            "admitted": False,
            "error": str(exc),
            "t09_accepted": False,
            "t10_accepted": False,
            "vendor_rights_verified": False,
            "release_evidence": False,
            "live_orders_enabled": False,
        }, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
