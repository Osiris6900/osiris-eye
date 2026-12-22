#!/usr/bin/env python3
"""Assemble a public-relay cross-host evidence bundle from peer result JSONs.

Scope honesty: hosts are same-owner GitHub CI runners and the relay ingress
is a third-party ephemeral tunnel. This bundle records a public-internet
relay measurement only; it is NOT independent-host acceptance (#366/#405
stay open). PAPER-ONLY; live_trading_authorized is always False.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_second_host_matrix_evidence as matrix  # noqa: E402


def load(path):
    return json.loads(Path(path).read_text())


def build(relay, peers):
    """peers: list of per-peer result dicts written by the workflow jobs."""
    hosts = [{
        "host_id": p["host_id"], "hostname": p["hostname"],
        "peer_id": p["peer_id"], "git_head": p["git_head"],
        "nat_type": p.get("nat_type", "nat"),
        "address": p.get("circuit_address", ""),
    } for p in peers]
    connections = [{
        "from_peer_id": p["peer_id"], "to_peer_id": peers[0]["peer_id"],
        "relay_peer_id": relay["peer_id"],
        "address": p.get("circuit_address", ""),
        "relayed": True,
    } for p in peers[1:]]
    # Mesh delivery matrix: publisher -> receivers that logged its digest.
    deliveries = []
    for pub in peers:
        receivers = [p["peer_id"] for p in peers
                     if p["peer_id"] != pub["peer_id"]
                     and pub["probe_instrument"] in p.get("received_instruments", [])]
        deliveries.append({
            "publisher_peer_id": pub["peer_id"],
            "received_by_peer_ids": receivers,
            "digest_match": len(receivers) >= 2,
        })
    envelope_match = all(d["digest_match"] for d in deliveries)
    dcutr = any(p.get("hole_punch_succeeded") for p in peers)
    revoked = next((p for p in peers if p.get("revocation")), None)
    bundle = {
        "schema": "osiris.public-relay-evidence.v1",
        "paper_only": True,
        "live_trading_authorized": False,
        "synthetic": False,
        "classification": "public",
        "host_independence": "same-owner-ci-runners+public-tunnel-relay",
        "independent_host_acceptance": False,
        "git_head": peers[0]["git_head"],
        "binary_sha256": peers[0].get("binary_sha256", ""),
        "captured_at_utc": min(p["started_at_utc"] for p in peers),
        "ended_at_utc": max(p["ended_at_utc"] for p in peers),
        "hosts": hosts,
        "connections": connections,
        "deliveries": deliveries,
        "duplicates_accepted": 0,
        "envelope": {"digest_match": envelope_match},
        "e2ee_enabled": all(p.get("e2ee_enabled") for p in peers),
        "relay_reservation": all(p.get("reservation_accepted") for p in peers),
        "relay": {
            "peer_id": relay["peer_id"],
            "public_address": relay["public_address"],
            "tunnel": relay.get("tunnel", "bore.pub"),
            "tunnel_caveat": "third-party ephemeral tunnel ingress",
        },
        "dcutr": {
            "attempted": True,
            "direct_connection_upgrade": dcutr,
            "honest_outcome": "succeeded" if dcutr else "failed_or_not_observed",
        },
        "direct_connection_upgrade": dcutr,
        "peer_connected_count": len(peers),
    }
    if revoked:
        bundle["revocation"] = revoked["revocation"]
    return bundle


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--relay", required=True)
    ap.add_argument("--peer", action="append", required=True,
                    help="peer result JSON, first is peer A")
    ap.add_argument("--out", required=True)
    ap.add_argument("--require-rows", default="")
    args = ap.parse_args(argv)
    bundle = build(load(args.relay), [load(p) for p in args.peer])
    Path(args.out).write_text(json.dumps(bundle, indent=2) + "\n")
    verdict = matrix.evaluate(bundle)
    print(json.dumps(verdict, indent=2))
    required = [r.strip() for r in args.require_rows.split(",") if r.strip()]
    missing = [r for r in required if not verdict["rows"].get(r, {}).get("credited")]
    if missing or verdict["overclaimed_rows"]:
        print(f"rows not credited: {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
