#!/usr/bin/env python3
"""Refresh the seeded exchange holiday calendar, fail-closed and offline.

Modes:
  --check                 validate the seeded calendar as-is.
  --derive-xnys YEAR      print a rule-derived XNYS refresh fragment for
                          YEAR (public NYSE holiday rules; labelled
                          "rule-derived public schedule, not licensed
                          vendor data"). With --apply, merge it in.
  --ingest FILE           validate an operator-supplied refresh fragment
                          (same schema; every new source needs publisher,
                          title, published, retrieved, https url, kind and
                          licence_note) and show the merged coverage.
                          With --apply, write the merged calendar.

Without --apply nothing is written. A fragment that is unprovenanced,
leaves a coverage gap, or rewrites seeded rows is rejected and the
seeded calendar is left untouched, so dates outside coverage keep
failing closed. This script never fetches anything from the network:
sourced notices are ingested from a local file the operator retrieved.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "services" / "quant-api" / "src"))

from osiris_api.calendar_refresh import (
    derive_xnys_year,
    merge_refresh,
    validate_calendar_payload,
)

CALENDAR_PATH = (
    REPO / "services" / "quant-api" / "src" / "osiris_api" / "exchange_holiday_calendar.json"
)


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _dump(payload: dict) -> str:
    """Serialize in the seeded file's style: row objects stay on one line."""

    def render(value: object, indent: int) -> str:
        pad = "  " * indent
        if isinstance(value, dict):
            if indent >= 3 and all(not isinstance(v, (dict, list)) for v in value.values()):
                return json.dumps(value)
            items = [
                f"{pad}  {json.dumps(key)}: {render(item, indent + 1)}"
                for key, item in value.items()
            ]
            return "{\n" + ",\n".join(items) + f"\n{pad}}}"
        if isinstance(value, list):
            if not value:
                return "[]"
            items = [f"{pad}  {render(item, indent + 1)}" for item in value]
            return "[\n" + ",\n".join(items) + f"\n{pad}]"
        return json.dumps(value)

    return render(payload, 0) + "\n"


def _report(payload: dict) -> None:
    for venue, body in sorted(payload["venues"].items()):
        print(
            f"{venue}: {body['coverage_start']}..{body['coverage_end']} "
            f"holidays={len(body.get('holidays', []))} "
            f"early_closes={len(body.get('early_closes', []))}"
        )
    for source_id, source in sorted(payload["sources"].items()):
        kind = source.get("kind", "legacy")
        print(f"source {source_id}: kind={kind} published={source.get('published')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="validate the seeded calendar")
    group.add_argument("--derive-xnys", type=int, metavar="YEAR")
    group.add_argument("--ingest", type=Path, metavar="FILE")
    parser.add_argument("--apply", action="store_true", help="write the merged calendar")
    parser.add_argument(
        "--derived-on",
        type=date.fromisoformat,
        default=date.today(),
        help="derivation/retrieval date for --derive-xnys (default: today)",
    )
    parser.add_argument("--calendar", type=Path, default=CALENDAR_PATH)
    args = parser.parse_args(argv)

    existing = _load(args.calendar)
    try:
        if args.check:
            validate_calendar_payload(existing, existing=existing)
            _report(existing)
            print("calendar valid")
            return 0
        if args.derive_xnys is not None:
            fragment = derive_xnys_year(args.derive_xnys, derived_on=args.derived_on)
            if not args.apply:
                print(json.dumps(fragment, indent=2))
                return 0
        else:
            fragment = _load(args.ingest)
        merged = merge_refresh(existing, fragment)
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"refresh rejected, seeded calendar untouched: {exc}", file=sys.stderr)
        return 1
    _report(merged)
    if args.apply:
        args.calendar.write_text(_dump(merged), encoding="utf-8")
        print(f"written: {args.calendar}")
    else:
        print("dry run only; re-run with --apply to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
