#!/usr/bin/env python3
"""Offline fail-closed inventory of operator-provided market-data licence evidence.

Valid metadata does not establish vendor rights or authorize a live feed.
"""
from __future__ import annotations

import argparse
from datetime import date
import ipaddress
import json
import re
from pathlib import Path
from urllib.parse import urlparse

SHA = re.compile(r"[0-9a-f]{64}\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")


def _is_filler_hex(value) -> bool:
    """Repeated-block hex (``aaaa…``/``abab…``) is template filler, never
    a real evidence digest; it must not pass this gate."""
    return isinstance(value, str) and bool(value) and any(
        value == (value[:period] * (len(value) // period + 1))[:len(value)]
        for period in range(1, len(value) // 2 + 1))


def _label(value, limit=200):
    return isinstance(value, str) and 0 < len(value) <= limit \
        and value == value.strip() \
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_constant(name):
    raise ValueError(f"non-finite JSON constant: {name}")
ALLOWED = {"internal_research", "paper_trading", "derived_data", "redistribution"}


def validate(record: object, *, as_of: date) -> dict:
    problems = []
    if not isinstance(record, dict) or set(record) != {
        "schema", "vendor", "contract_reference", "reviewer", "reviewed_on",
        "expires_on", "permitted_uses", "instruments", "evidence_url",
        "evidence_sha256", "vendor_countersignature_verified",
    }:
        return {"metadata_valid": False, "errors": ["invalid_shape"],
                "vendor_rights_verified": False, "t09_accepted": False}
    if record["schema"] != "osiris.vendor-entitlement-evidence.v1":
        problems.append("invalid_schema")
    for key in ("vendor", "contract_reference", "reviewer"):
        if not _label(record[key]):
            problems.append("invalid_" + key)
    if _label(record["vendor"]) and _label(record["reviewer"]) \
            and record["vendor"].casefold() == record["reviewer"].casefold():
        # The vendor reviewing its own entitlement is not a review.
        problems.append("reviewer_is_vendor")
    try:
        if not all(isinstance(record[k], str) and _DATE.fullmatch(record[k])
                   for k in ("reviewed_on", "expires_on")):
            raise ValueError("dates must be YYYY-MM-DD")
        reviewed = date.fromisoformat(record["reviewed_on"])
        expires = date.fromisoformat(record["expires_on"])
        if reviewed > as_of or expires < as_of or expires < reviewed:
            problems.append("expired_or_future_review")
    except (TypeError, ValueError):
        problems.append("invalid_dates")
    uses = record["permitted_uses"]
    if not isinstance(uses, list) or not uses or len(uses) != len(set(map(str, uses))) or any(
        not isinstance(x, str) or x not in ALLOWED for x in uses
    ):
        problems.append("invalid_permitted_uses")
    instruments = record["instruments"]
    if not isinstance(instruments, list) or not 1 <= len(instruments) <= 1000 or any(
        not _label(x, 100) or any(c.isspace() for c in x) for x in instruments
    ) or len({x.casefold() for x in instruments
              if isinstance(x, str)}) != len(instruments):
        problems.append("invalid_instruments")
    url = record["evidence_url"]
    try:
        parsed = urlparse(url) if isinstance(url, str) else None
        host = parsed.hostname if parsed else None
        try:
            ip = ipaddress.ip_address(host) if host else None
        except ValueError:
            ip = None
        valid_url = (parsed and parsed.scheme == "https" and host
                     and host != "localhost" and not host.endswith(".localhost")
                     and (ip is None or ip.is_global)
                     and not any(c.isspace() or ord(c) < 32 or ord(c) == 127
                                 for c in url)
                     and not parsed.username and not parsed.password
                     and len(url) <= 2048 and (parsed.port is None or parsed.port > 0))
    except ValueError:
        valid_url = False
    if not valid_url:
        problems.append("invalid_evidence_url")
    digest = record["evidence_sha256"]
    if not isinstance(digest, str) or not SHA.fullmatch(digest) \
            or _is_filler_hex(digest):
        problems.append("invalid_evidence_sha256")
    if type(record["vendor_countersignature_verified"]) is not bool:
        problems.append("invalid_countersignature_flag")
    return {
        "metadata_valid": not problems,
        "errors": problems,
        "vendor_rights_verified": False,
        "contract_authenticity_verified": False,
        "live_feed_authorized": False,
        "redistribution_authorized": False,
        "t09_accepted": False,
        "boundary": "metadata_only_operator_must_verify_original_contract",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    parser.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    args = parser.parse_args()
    try:
        result = validate(json.loads(args.record.read_text(encoding="utf-8"),
                                      object_pairs_hook=_unique_object,
                                      parse_constant=_reject_constant),
                          as_of=args.as_of)
    except (OSError, ValueError) as exc:
        result = {"metadata_valid": False, "errors": [str(exc)], "t09_accepted": False}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["metadata_valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
