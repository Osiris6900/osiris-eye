#!/usr/bin/env python3
"""Gate evidence-prep from ghost keyless data (honest, fail-closed).

Wires the local keyless archive freshness/chain summary and the offline
ghost consistency checker into a gate/data-pipeline evidence-prep JSON
(T07/T08/T10 preparation). This is preparation only: keyless is NOT
licensed, so T09 (feed entitlements / redistribution rights) stays
``Remaining`` with ``acceptance_satisfied=false`` no matter how fresh or
consistent the ghost data is. Nothing here promotes a gate, authorizes
peer relay/redistribution, or authorizes live trading.

Fail-closed: a missing archive is ``unavailable``, stale series withhold
signal use, a broken/tampered hash chain is ``rejected``, and any input
claiming ``licensed=true`` (or redistribution/relay/live rights) is
rejected with a named reason instead of being laundered into evidence.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "services" / "quant-api" / "src"))

from check_ghost_keyless_consistency import check as ghost_check  # noqa: E402
from osiris_api.keyless_pipeline import (  # noqa: E402
    DEFAULT_MAX_STALE_SECONDS,
    archive_path,
    archive_summary,
)

SCHEMA = "osiris.gate-ghost-keyless-evidence-prep.v1"
PREP_GATES = ("T07", "T08", "T10")
LABELS = {
    "access": "keyless",
    "licensed": False,
    "vendor_rights_verified": False,
    "redistribution_authorized": False,
    "relay_to_peers_authorized": False,
    "live_trading_authorized": False,
}
_FORBIDDEN_CLAIMS = (
    "licensed", "vendor_rights_verified", "redistribution_authorized",
    "relay_to_peers_authorized", "live_trading_authorized",
    "acceptance_satisfied",
)


def _forbidden_claims(value: object, path: str = "$") -> list[str]:
    """Named paths where an input claims rights keyless data cannot grant."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _FORBIDDEN_CLAIMS and item is True:
                found.append(f"{path}.{key}")
            found.extend(_forbidden_claims(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_forbidden_claims(item, f"{path}[{index}]"))
    return found


def _gate_statuses(gate_file: Path) -> dict:
    """Copy current T07/T08/T09/T10 status from the gate inventory.

    Read-only: this script never writes the inventory and never promotes
    a gate. A missing/unreadable inventory fails closed to unknown.
    """
    try:
        inventory = json.loads(gate_file.read_text(encoding="utf-8"))
        items = {item["id"]: item for item in inventory["items"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {gate: {"status": "unknown", "acceptance_satisfied": False}
                for gate in (*PREP_GATES, "T09")}
    result = {}
    for gate in (*PREP_GATES, "T09"):
        item = items.get(gate, {})
        result[gate] = {
            "status": item.get("status", "unknown"),
            "acceptance_satisfied": item.get("acceptance_satisfied") is True,
        }
    return result


def build_evidence(*, archive: Path | None = None,
                   ghost_payload: object = None,
                   gate_file: Path | None = None,
                   max_stale_seconds: float = DEFAULT_MAX_STALE_SECONDS,
                   clock=lambda: datetime.now(UTC)) -> dict:
    """Build evidence-prep JSON; stale/broken/claiming inputs fail closed."""
    now = clock()
    errors: list[str] = []
    claims = _forbidden_claims(ghost_payload) if ghost_payload is not None else []
    if claims:
        errors.append("licence_or_rights_claim_rejected:" + ",".join(claims))

    target = archive_path() if archive is None else Path(archive)
    try:
        summary = archive_summary(
            path=target, max_stale_seconds=max_stale_seconds, clock=clock)
    except (ValueError, OSError) as exc:
        summary = None
        errors.append(f"keyless_archive_rejected:{exc}")

    ghost = None
    if ghost_payload is not None and not claims:
        ghost = ghost_check(ghost_payload, now_ms=int(now.timestamp() * 1000))
        if ghost["status"] != "consistent":
            errors.append("ghost_consistency_rejected:"
                          + ",".join(ghost["errors"]))

    fresh = bool(summary and summary["fresh"] and summary["signals_allowed"])
    if summary is not None and not summary["available"]:
        errors.append("keyless_archive_unavailable")
    elif summary is not None and not fresh:
        errors.append("keyless_archive_stale")

    gates = _gate_statuses(
        gate_file or ROOT / "docs" / "release-gate-status.json")
    # Keyless data can never satisfy T09: force the honest label in this
    # prep artifact regardless of freshness/consistency. (The inventory
    # itself is untouched; if a real licence ever lands, the inventory
    # changes through its own reviewed process, not through this script.)
    gates["T09"] = {"status": "Remaining", "acceptance_satisfied": False}

    ready = fresh and not errors
    return {
        "schema": SCHEMA,
        "status": "evidence_prep_ready" if ready else "not_ready",
        "evidence_prep_only": True,
        "acceptance_satisfied": False,
        "gate_promotion": False,
        "prep_gates": list(PREP_GATES),
        "gates": gates,
        "t09_status": "Remaining",
        "t09_blocker": (
            "keyless ghost data is not licensed; vendor entitlement / "
            "redistribution rights have not been supplied"),
        "evaluated_at": now.isoformat(),
        "max_stale_seconds": max_stale_seconds,
        "keyless_archive": summary,
        "ghost_consistency": ghost,
        "errors": sorted(set(errors)),
        **LABELS,
        "live_execution": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=None,
                        help="keyless archive JSONL (default: configured path)")
    parser.add_argument("--ghost-fixture", type=Path, default=None,
                        help="ghost consistency fixture JSON")
    parser.add_argument("--gate-file", type=Path, default=None)
    parser.add_argument("--max-stale-seconds", type=float,
                        default=DEFAULT_MAX_STALE_SECONDS)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    ghost_payload = None
    if args.ghost_fixture is not None:
        try:
            ghost_payload = json.loads(
                args.ghost_fixture.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            ghost_payload = {"unreadable_fixture": str(exc)}
    result = build_evidence(
        archive=args.archive, ghost_payload=ghost_payload,
        gate_file=args.gate_file, max_stale_seconds=args.max_stale_seconds)
    text = json.dumps(result, sort_keys=True, indent=2)
    if args.output is not None:
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if result["status"] == "evidence_prep_ready" else 2


if __name__ == "__main__":
    raise SystemExit(main())
