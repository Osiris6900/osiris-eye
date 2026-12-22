#!/usr/bin/env python3
"""Market pulse (spec path): one keyless global-market collection cycle.

Wraps ``osiris_api.data.global_nexus.GlobalNexus`` (which wraps the
existing ``global_market_watch`` keyless pollers). Prints a JSON summary
of what the public sources actually returned -- counts per
provider/instrument, per-source errors and latencies. Nothing is
fabricated: if every source fails, the pulse reports zero observations
and exits non-zero unless ``--allow-empty`` is given.

Optional ``--db PATH`` also ingests through the existing fail-closed
gates into that research store. Paper-only; no orders, no broker,
``live_trading_authorized`` is always false.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "quant-api" / "src"))

from osiris_api.data.global_nexus import GlobalNexus  # noqa: E402


def run_pulse(*, db_path: str | None = None, timeout_seconds: float = 8.0,
              nexus: GlobalNexus | None = None, transport=None) -> dict:
    """Run one pulse and return the summary dict (no printing)."""
    nexus = nexus or GlobalNexus()
    if db_path:
        from osiris_api.data_store import ResearchStore

        result = nexus.collect_and_ingest(
            ResearchStore(db_path), transport=transport,
            timeout_seconds=timeout_seconds)
        return {
            "pulse": "market_pulse",
            "mode": "collect_and_ingest",
            "fetched": result["fetched"],
            "ingested": result["ingested"],
            "duplicates_skipped": result["duplicates_skipped"],
            "rejected": result["rejected"],
            "source_errors": result["source_errors"],
            "latencies": result["latencies"],
            "collected_at": result["collected_at"],
            "paper_only": True,
            "live_trading_authorized": False,
        }
    result = nexus.collect(transport=transport, timeout_seconds=timeout_seconds)
    return {
        "pulse": "market_pulse",
        "mode": "collect_only",
        "fetched": len(result["observations"]),
        "by_provider": result["by_provider"],
        "by_instrument": result["by_instrument"],
        "source_errors": result["errors"],
        "latencies": result["latencies"],
        "collected_at": result["collected_at"],
        "paper_only": True,
        "live_trading_authorized": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="research store path; also ingest (gated)")
    parser.add_argument("--timeout-seconds", type=float, default=8.0)
    parser.add_argument("--allow-empty", action="store_true",
                        help="exit 0 even if no source returned a quote")
    args = parser.parse_args(argv)
    try:
        summary = run_pulse(db_path=args.db,
                            timeout_seconds=args.timeout_seconds)
    except (ValueError, RuntimeError) as exc:
        print(json.dumps({"pulse": "market_pulse", "error": str(exc),
                          "paper_only": True,
                          "live_trading_authorized": False}))
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    if summary["fetched"] == 0 and not args.allow_empty:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
