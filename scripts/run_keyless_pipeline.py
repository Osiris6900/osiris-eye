#!/usr/bin/env python3
"""Run one keyless data pipeline ingest, or print the archive summary.

Live read-only Coinbase/Kraken public fetch into the local hash-chained
archive (OSIRIS_KEYLESS_ARCHIVE_PATH or services/quant-api/data/).
Keyless data is not licensed and is never relayed to P2P peers.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.keyless_pipeline import archive_summary, ingest_keyless  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("ingest", "summary"))
    parser.add_argument("--hours", type=float, default=3)
    args = parser.parse_args()
    try:
        result = (ingest_keyless(hours=args.hours) if args.operation == "ingest"
                  else archive_summary())
    except ValueError as error:
        print(json.dumps({"passed": False, "error": str(error),
                          "licensed": False, "live_trading_authorized": False},
                         sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
