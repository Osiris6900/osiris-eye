#!/usr/bin/env python3
"""Operator CLI for the gated #364 legacy paper-history import.

Default is a read-only dry run (plan only, nothing written). ``--apply``
additionally requires the signed-decision environment variable
``OSIRIS_LEGACY_IMPORT_DECISION`` to equal ``--decision-id``, the exact
``--expected-sha256`` of the legacy file from the decision record, and the
confirmation literal. Without a signed decision this tool cannot import.
Paper-only; ``live_trading_authorized`` remains false.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

from osiris_api.legacy_paper_import import (
    CONFIRM_LITERAL,
    OPTIONS,
    apply_legacy_import,
    plan_legacy_import,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-db", required=True,
                        help="path to the retained legacy synthetic ledger")
    parser.add_argument("--option", choices=OPTIONS, required=True)
    parser.add_argument("--apply", action="store_true",
                        help="apply the import (default: dry-run plan only)")
    parser.add_argument("--decision-id",
                        help="signed decision id; must equal "
                             "OSIRIS_LEGACY_IMPORT_DECISION")
    parser.add_argument("--expected-sha256",
                        help="SHA-256 of the legacy file from the decision record")
    parser.add_argument("--confirm",
                        help=f"must be exactly {CONFIRM_LITERAL}")
    args = parser.parse_args(argv)
    try:
        if not args.apply:
            result = plan_legacy_import(args.legacy_db, option=args.option)
            result = {**result, "status": "dry_run", "rows_written": 0}
        else:
            if not args.decision_id or not args.expected_sha256 or not args.confirm:
                parser.error(
                    "--apply requires --decision-id, --expected-sha256 and --confirm"
                )
            result = apply_legacy_import(
                args.legacy_db, option=args.option,
                decision_id=args.decision_id,
                expected_source_sha256=args.expected_sha256,
                confirm=args.confirm,
                imported_at=datetime.now(timezone.utc).isoformat(),
            )
    except ValueError as exc:
        print(json.dumps({"status": "refused", "reason": str(exc),
                          "live_trading_authorized": False}, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
