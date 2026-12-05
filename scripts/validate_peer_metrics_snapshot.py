#!/usr/bin/env python3
"""Validate an operator-supplied /peer-metrics JSON file.

The review checks the counter contract and hashes the bytes. It does not
contact a host, prove where the file came from, or move a release gate.
Exit 0 when the document matches the contract. Exit 1 when it does not.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "quant-api" / "src"))

from osiris_api.p2p_local_peer_metrics import review_snapshot_bytes  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="Saved /peer-metrics JSON file")
    args = parser.parse_args(argv)
    try:
        raw = args.snapshot.read_bytes()
    except OSError as exc:
        print(json.dumps({
            "schema": "osiris.peer-metrics-snapshot-review.v1",
            "valid": False,
            "reason": "snapshot_unreadable",
            "independent_host_provenance_verified": False,
            "live_trading_authorized": False,
            "detail_omitted": True,
        }))
        print(f"snapshot_unreadable: {exc.__class__.__name__}", file=sys.stderr)
        return 1
    review = review_snapshot_bytes(raw)
    print(json.dumps(review, sort_keys=True))
    return 0 if review["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
