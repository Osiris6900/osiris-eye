"""Compare two paper audit chains without merging them.

The canonical paper journal is a hash chain in one SQLite file. This module
checks a second chain against it: an identical history or a prefix already
stored is a duplicate replay, a longer remote chain is not applied, and a
fork is refused. Cash, positions and orders are left untouched.

Two lists that share a prefix and then differ can be a copied file or two
books that started from the same initialization. The comparison does not
decide which. It does not talk to another host. ``account_consensus_verified``
stays false. Live trading stays disabled.
"""
from __future__ import annotations

from typing import Any

from .paper_execution import _row_hash

_FIELDS = {"seq", "client_order_id", "event", "payload", "prev_hash", "row_hash"}
_MAX_CHAIN = 200_000


def verify_audit_chain(rows: object) -> str | None:
    """Return the head hash, or None for an empty chain. Fail closed otherwise."""
    if not isinstance(rows, list):
        raise ValueError("invalid_audit_chain")
    if len(rows) > _MAX_CHAIN:
        raise ValueError("audit_chain_too_large")
    prev = "GENESIS"
    for expected, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or set(row) != _FIELDS:
            raise ValueError("invalid_audit_chain")
        if type(row["seq"]) is not int or row["seq"] != expected:
            raise ValueError("audit_chain_corrupt")
        client_order_id = row["client_order_id"]
        if client_order_id is not None and not isinstance(client_order_id, str):
            raise ValueError("invalid_audit_chain")
        for key in ("event", "payload", "prev_hash", "row_hash"):
            if not isinstance(row[key], str) or len(row[key]) > 1_048_576:
                raise ValueError("invalid_audit_chain")
        digest = _row_hash(prev, expected, row["event"], client_order_id, row["payload"])
        if row["prev_hash"] != prev or row["row_hash"] != digest:
            raise ValueError("audit_chain_corrupt")
        prev = row["row_hash"]
    return None if not rows else prev


def classify_audit_replay(local: object, remote: object) -> dict[str, Any]:
    """Classify ``remote`` against ``local``. Never writes either chain.

    ``duplicate`` means every remote row is already a prefix of local.
    ``extension_refused`` means remote continues local with new rows. Those
    rows are not appended. ``conflict_refused`` means the chains fork, or
    they do not share a prefix.
    """
    local_head = verify_audit_chain(local)
    remote_head = verify_audit_chain(remote)
    local_rows = local if isinstance(local, list) else []
    remote_rows = remote if isinstance(remote, list) else []
    common = 0
    limit = min(len(local_rows), len(remote_rows))
    while common < limit and local_rows[common]["row_hash"] == remote_rows[common]["row_hash"]:
        common += 1
    if common == len(local_rows) == len(remote_rows):
        status, disposition = "converged", "duplicate"
    elif common == len(local_rows):
        status, disposition = "remote_extends_local", "extension_refused"
    elif common == len(remote_rows):
        status, disposition = "local_extends_remote", "duplicate"
    elif common == 0:
        status, disposition = "unrelated", "conflict_refused"
    else:
        status, disposition = "diverged", "conflict_refused"
    return {
        "status": status,
        "disposition": disposition,
        "common_prefix": common,
        "local_length": len(local_rows),
        "remote_length": len(remote_rows),
        "local_head": local_head,
        "remote_head": remote_head,
        "diverged_at": common + 1 if status in {"diverged", "unrelated"} else None,
        "applied": False,
        "writes": 0,
        "account_consensus_verified": False,
        "live_execution": False,
        "measurement_class": "single_process_comparison",
        "independent_hosts": False,
    }
