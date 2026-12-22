#!/usr/bin/env python3
"""Run keyless ingest (once or continuous loop), summary, or freshness.

Live read-only Coinbase/Kraken public fetch into the local hash-chained
archive (OSIRIS_KEYLESS_ARCHIVE_PATH or services/quant-api/data/).
Keyless data is not licensed and is never relayed to P2P peers.

Continuous/scheduled mode:
  python scripts/run_keyless_pipeline.py loop [--interval-seconds 60]
      [--max-backoff-seconds 900] [--max-iterations 0] [--hours 1]
``--max-iterations 0`` runs until interrupted (systemd/service); a
positive count suits cron-style bounded runs. Failures/degradation back
off exponentially (delay doubles per consecutive failure, capped).
``freshness`` exits 0 only when every expected series is fresh, else 2
(fail-closed for monitors/signals).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.keyless_pipeline import (  # noqa: E402
    archive_summary,
    freshness_status,
    ingest_keyless,
    run_ingest_loop,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation",
                        choices=("ingest", "summary", "loop", "freshness"))
    parser.add_argument("--hours", type=float, default=None,
                        help="ingest window; default 3 (ingest) / 1 (loop)")
    parser.add_argument("--interval-seconds", type=float, default=60)
    parser.add_argument("--max-backoff-seconds", type=float, default=900)
    parser.add_argument("--max-iterations", type=int, default=0,
                        help="loop only; 0 = run until interrupted")
    args = parser.parse_args()
    try:
        if args.operation == "ingest":
            result = ingest_keyless(hours=args.hours or 3)
        elif args.operation == "summary":
            result = archive_summary()
        elif args.operation == "freshness":
            result = freshness_status()
            print(json.dumps(result, sort_keys=True))
            return 0 if result["signals_allowed"] else 2
        else:
            result = run_ingest_loop(
                interval_seconds=args.interval_seconds,
                max_backoff_seconds=args.max_backoff_seconds,
                max_iterations=args.max_iterations or None,
                hours=args.hours or 1)
    except KeyboardInterrupt:
        print(json.dumps({"passed": False, "error": "interrupted",
                          "licensed": False,
                          "live_trading_authorized": False}, sort_keys=True))
        return 130
    except ValueError as error:
        print(json.dumps({"passed": False, "error": str(error),
                          "licensed": False, "live_trading_authorized": False},
                         sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
