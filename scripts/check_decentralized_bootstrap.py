#!/usr/bin/env python3
"""Fail-closed audit of the no-single-bootstrap operating configuration.

This is configuration validation, NOT a claim of Internet connectivity,
NAT traversal, decentralized peer discovery, or successful E2EE.
"""
import argparse
import ipaddress
import json
from pathlib import Path
import re


def _label(value, limit=128):
    return isinstance(value, str) and 0 < len(value) <= limit \
        and value == value.strip() \
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def _valid_multiaddr(address):
    """Strict /<ip4|ip6|dns4|dns6>/<host>/<tcp|udp>/<port>/p2p/<peer-id>.

    A prefix check alone passed /ip4/999.999.1.1/tcp/99999/p2p/x and
    /dns4//p2p/y<space>: a declared bootstrap that can never be dialled.
    """
    if not isinstance(address, str) or len(address) > 512 \
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127
                   for c in address):
        return None
    parts = address.split("/")
    if len(parts) != 7 or parts[0] != "" or parts[5] != "p2p":
        return None
    proto, host, transport, port, peer_id = \
        parts[1], parts[2], parts[3], parts[4], parts[6]
    if proto not in ("ip4", "ip6", "dns4", "dns6") \
            or transport not in ("tcp", "udp"):
        return None
    if proto in ("ip4", "ip6"):
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return None
        if (proto == "ip4") != (ip.version == 4):
            return None
    elif not host or len(host) > 253 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?",
                         label) for label in host.split(".")):
        return None
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", peer_id):
        return None
    return peer_id


def validate(config):
    if not isinstance(config, dict) or set(config) != {
            "bootstrap_peers", "central_authority_required"}:
        raise ValueError("configuration must be an exact object")
    peers = config.get("bootstrap_peers")
    if not isinstance(peers, list) or not 2 <= len(peers) <= 1000:
        raise ValueError("at least two independently operated bootstrap peers required")
    seen_ids, seen_operators = set(), set()
    for entry in peers:
        if not isinstance(entry, dict) or set(entry) != {"multiaddr", "operator"}:
            raise ValueError("each bootstrap peer must be an exact object")
        address, operator = entry.get("multiaddr"), entry.get("operator")
        peer_id = _valid_multiaddr(address)
        if peer_id is None:
            raise ValueError("bootstrap requires a valid network multiaddr ending with peer identity")
        if not _label(operator):
            raise ValueError("bootstrap operator must be declared")
        if peer_id in seen_ids:
            raise ValueError("invalid or repeated peer identity")
        seen_ids.add(peer_id)
        # "Alice"/"alice" is one operator, not two independent ones.
        seen_operators.add(operator.casefold())
    if len(seen_operators) < 2:
        raise ValueError("bootstrap peers must have distinct declared operators")
    if config.get("central_authority_required") is not False:
        raise ValueError("central_authority_required must be false")
    return {"status": "configuration_pass", "bootstrap_peers": len(peers),
            "distinct_declared_operators": len(seen_operators),
            "verified_network_independence": False,
            "verified_public_reachability": False}


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_constant(name):
    raise ValueError(f"non-finite JSON constant: {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(validate(json.loads(
            args.config.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant))))
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        parser.exit(1, f"BLOCKED: {exc}\n")


if __name__ == "__main__":
    main()
