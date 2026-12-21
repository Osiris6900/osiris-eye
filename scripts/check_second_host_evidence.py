#!/usr/bin/env python3
"""Validate `osiris.second-host-evidence.v1` bundles for #366/#405.

This is evidence *tooling*, not acceptance. It re-derives the topology
classification from the bootstrap multiaddr instead of trusting the label
the capture script wrote, cross-checks a pair/set of bundles against each
other, and reports which runbook matrix rows the bundles could even
*candidate* for. It never satisfies a matrix row: rows in
docs/external-packets/366-405-second-host-acceptance-runbook.md still
require genuinely independent hosts, sustained/relay/DCUtR runs and an
independent reviewer. In particular a Tailscale/CGNAT overlay connection
(e.g. cross-host workflow run #415) proves overlay reachability only --
never public-NAT traversal, relay, or hole-punch acceptance.

PAPER-ONLY. Exit 0 = bundles are internally consistent (not acceptance);
exit 1 = inconsistent/overclaimed; exit 2 = unreadable input.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "osiris.second-host-evidence.v1"
_SHA40 = re.compile(r"[0-9a-f]{40}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_TS = re.compile(r"\d{8}T\d{6}Z\Z")
# Strength order: a bundle may claim at most the derived class.
_STRENGTH = {
    "single-node": 0,
    "loopback": 1,
    "private-lan": 2,
    "link-local": 2,
    "overlay-candidate": 3,
    "tailscale-overlay-candidate": 3,
    "dns-unresolved": 3,
    "cross-host-candidate": 4,
}
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # RFC 6598; Tailscale uses this


def classify_peer(peer: str) -> str:
    """Derive topology class from a bootstrap multiaddr; fail closed."""
    if not peer:
        return "single-node"
    parts = peer.strip("/").split("/")
    if len(parts) < 2:
        return "dns-unresolved"
    proto, host = parts[0], parts[1]
    if proto in ("dns4", "dns6", "dnsaddr", "dns"):
        return "dns-unresolved"  # resolution could land anywhere; prove nothing
    if proto not in ("ip4", "ip6"):
        return "dns-unresolved"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "dns-unresolved"
    if ip.is_loopback:
        return "loopback"
    if ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return "link-local"  # never a reachable independent host; weakest bucket
    if ip.is_link_local:
        return "link-local"
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT:
        return "overlay-candidate"
    if ip.is_private:
        return "private-lan"
    if ip.is_global:
        return "cross-host-candidate"
    return "private-lan"


def peer_id_of(peer: str) -> str:
    parts = peer.strip("/").split("/")
    for i, part in enumerate(parts[:-1]):
        if part == "p2p":
            return parts[i + 1]
    return ""


def validate_bundle(data: object) -> tuple[list[str], str]:
    """Return (errors, derived_class)."""
    if not isinstance(data, dict):
        return ["bundle_not_object"], "single-node"
    errors: list[str] = []
    if data.get("schema") != SCHEMA:
        errors.append("schema_mismatch")
    if data.get("live_trading_authorized") is not False:
        errors.append("live_trading_authorized_not_false")
    if data.get("paper_only") is not True:
        errors.append("paper_only_not_true")
    if not isinstance(data.get("git_head"), str) or not _SHA40.fullmatch(data["git_head"]):
        errors.append("git_head_not_sha40")
    if not isinstance(data.get("binary_sha256"), str) or not _SHA256.fullmatch(data["binary_sha256"]):
        errors.append("binary_sha256_invalid")
    if not isinstance(data.get("captured_at_utc"), str) or not _TS.fullmatch(data["captured_at_utc"]):
        errors.append("captured_at_utc_invalid")
    else:
        try:
            datetime.strptime(data["captured_at_utc"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            errors.append("captured_at_utc_invalid")
    peer = data.get("bootstrap_peer")
    if not isinstance(peer, str):
        errors.append("bootstrap_peer_not_string")
        peer = ""
    derived = classify_peer(peer)
    claimed = data.get("classification")
    if claimed not in _STRENGTH:
        errors.append("classification_unknown")
    elif _STRENGTH[claimed] > _STRENGTH[derived]:
        errors.append(f"classification_overclaim:claimed={claimed},derived={derived}")
    # Legacy label is only honest inside the CGNAT range.
    if claimed == "tailscale-overlay-candidate" and derived != "overlay-candidate":
        errors.append("tailscale_label_outside_cgnat_range")
    connected = data.get("peer_connected_count")
    if type(connected) is not int or connected < 0:
        errors.append("peer_connected_count_invalid")
        connected = 0
    result = data.get("result")
    if result == "peer-connected":
        if not peer or connected < 1:
            errors.append("peer_connected_without_connection")
        if data.get("health_ok") != 1:
            errors.append("peer_connected_without_health")
        if not peer_id_of(peer):
            errors.append("bootstrap_peer_missing_peer_id")
    elif result == "single-node-healthy":
        if peer:
            errors.append("single_node_result_with_bootstrap_peer")
    elif result in ("peer-not-connected", "fail"):
        errors.append(f"result_not_passing:{result}")
    else:
        errors.append("result_unknown")
    if not isinstance(data.get("peer_id"), str) or not data["peer_id"].strip():
        errors.append("peer_id_missing")
    if peer and peer_id_of(peer) and peer_id_of(peer) == data.get("peer_id"):
        errors.append("bootstrap_peer_is_self")
    relayed = data.get("connection_relayed")
    if relayed not in ("true", "false", "not-observed"):
        errors.append("connection_relayed_unknown")
    host = data.get("host")
    if not isinstance(host, dict) or not str(host.get("hostname", "")).strip():
        errors.append("host_hostname_missing")
    blob = json.dumps(data)
    if "PRIVATE KEY" in blob or "node.key" in blob:
        errors.append("bundle_contains_key_material_marker")
    return errors, derived


def validate_set(bundles: list[dict]) -> dict:
    """Cross-check bundles; matrix rows are never satisfied by this tool."""
    errors: list[str] = []
    derived = []
    for i, bundle in enumerate(bundles):
        errs, cls = validate_bundle(bundle)
        derived.append(cls)
        errors += [f"bundle[{i}]:{e}" for e in errs]
    if len(bundles) >= 2:
        heads = {b.get("git_head") for b in bundles if isinstance(b, dict)}
        if len(heads) != 1:
            errors.append("git_head_mismatch_across_hosts")
        peer_ids = [b.get("peer_id") for b in bundles if isinstance(b, dict)]
        if len(set(peer_ids)) != len(peer_ids):
            errors.append("duplicate_peer_id_across_hosts")
        hostnames = [str((b.get("host") or {}).get("hostname", "")).strip().lower()
                     for b in bundles if isinstance(b, dict)]
        if len(set(hostnames)) != len(hostnames):
            errors.append("duplicate_hostname_not_independent")
        # At least one bundle must dial a peer_id another bundle owns.
        owned = set(peer_ids)
        dialed = {peer_id_of(str(b.get("bootstrap_peer", "")))
                  for b in bundles if isinstance(b, dict)} - {""}
        if not (dialed & owned):
            errors.append("no_cross_referenced_peer_id")
        stamps = []
        for b in bundles:
            try:
                stamps.append(datetime.strptime(b["captured_at_utc"], "%Y%m%dT%H%M%SZ"))
            except (KeyError, TypeError, ValueError):
                pass
        if len(stamps) == len(bundles) and (max(stamps) - min(stamps)).total_seconds() > 86400:
            errors.append("bundles_captured_more_than_24h_apart")
    strongest = max(derived, key=lambda c: _STRENGTH[c], default="single-node")
    candidate_rows: list[str] = []
    if not errors and len(bundles) >= 2 and strongest == "cross-host-candidate":
        candidate_rows = ["row1_direct_candidate_only"]
    elif not errors and len(bundles) >= 2 and strongest == "overlay-candidate":
        candidate_rows = ["overlay_reachability_only_not_a_matrix_row"]
    return {
        "schema": "osiris.second-host-evidence-verdict.v1",
        "consistent": not errors,
        "errors": errors,
        "derived_classifications": derived,
        "candidate_rows": candidate_rows,
        "matrix_rows_satisfied": [],
        "acceptance": False,
        "close_ready_366_405": False,
        "live_trading_authorized": False,
        "reason": ("Bundle consistency is not acceptance: independent-host "
                   "NAT/relay/DCUtR/open-mesh/soak/outage rows and independent "
                   "review remain required (runbook rows 3-8)."),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundles", nargs="+", help="evidence.json files")
    args = parser.parse_args(argv)
    bundles = []
    for name in args.bundles:
        try:
            bundles.append(json.loads(Path(name).read_text()))
        except (OSError, json.JSONDecodeError) as exc:
            print(json.dumps({"consistent": False, "errors": [f"unreadable:{name}:{exc}"],
                              "acceptance": False, "live_trading_authorized": False}))
            return 2
    verdict = validate_set(bundles)
    print(json.dumps(verdict, indent=2))
    return 0 if verdict["consistent"] else 1


if __name__ == "__main__":
    sys.exit(main())
