#!/usr/bin/env python3
"""Fail-closed validator: which #366/#405 runbook matrix rows can an
evidence bundle actually satisfy?

Input is an evidence bundle JSON as produced by
``scripts/second_host_evidence.sh`` (schema ``osiris.second-host-evidence.v1``)
or an extended multi-host bundle (``hosts`` / ``connections`` / ``deliveries``
lists, e.g. assembled from workflow artifacts). The matrix is
``docs/external-packets/366-405-second-host-acceptance-runbook.md`` §2.

Rules that must never regress:

* Overlay (Tailscale / 100.64.0.0/10 / ``*.ts.net``), loopback and
  private-LAN evidence can never credit rows 3-5 (NAT+relay, DCUtR
  hole-punch, open mesh) -- nor rows 6-8, which the runbook also requires
  on genuinely independent hosts. Overlay proves overlay reachability only.
* Single-node evidence credits no cross-host row.
* A row is credited only when every field that row needs is present and
  consistent (distinct peer ids, distinct host identity, relayed flag,
  binary/git identity, timestamps, envelope digest match). Missing or
  ``not-observed`` means not credited; there is no benefit of the doubt.
* The bundle's own ``classification`` claim is never trusted over the
  addresses it contains: the most restrictive (least credit) of claimed
  vs derived network class wins.
* ``live_trading_authorized`` must be exactly ``false`` (PAPER-ONLY).
* Bundles labelled ``"synthetic": true`` credit nothing unless the caller
  passes ``--allow-synthetic`` (test fixtures only); synthetic verdicts are
  marked as such and are never real evidence.

This validator judges evidence scope only. Crediting a row here does not
close #366/#405: independent-host acceptance and independent bundle review
remain external requirements in the runbook.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

_SHA40 = re.compile(r"[0-9a-f]{40}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PEER_IN_ADDR = re.compile(r"/p2p/([A-Za-z0-9]+)")
_IP_IN_ADDR = re.compile(r"/ip[46]/([^/]+)")

# Least-credit-first ordering; the minimum of claimed/derived wins.
_CLASS_RANK = {"loopback": 0, "single-node": 0, "lan": 1, "overlay": 2,
               "public": 3, "unknown": 0}
_CLAIMED_CLASS = {
    "single-node": "single-node",
    "loopback": "loopback",
    "tailscale-overlay-candidate": "overlay",
    "overlay": "overlay",
    "lan": "lan",
    "cross-host-candidate": "public",
    "public": "public",
}
_NAT_TYPES = {"full-cone", "restricted-cone", "port-restricted-cone",
              "symmetric", "cgnat", "nat", "double-nat"}

ROW_NAMES = {
    1: "direct reachable listener (cross-host)",
    2: "SSH-driven cross-host exchange",
    3: "NAT + relay",
    4: "hole-punch (DCUtR)",
    5: "open mesh (>=3 hosts)",
    6: "sustained load",
    7: "outage + recovery under traffic",
    8: "revocation / key rotation across hosts",
}
# Rows that require public-internet paths between independent hosts.
_PUBLIC_ONLY_ROWS = {3, 4, 5, 6, 7, 8}


def _addr_network_class(address: str) -> str | None:
    """Classify one multiaddr/host string; None if it carries no address."""
    if not isinstance(address, str) or not address:
        return None
    if ".ts.net" in address:
        return "overlay"
    match = _IP_IN_ADDR.search(address)
    raw = match.group(1) if match else address.strip()
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if ip.is_loopback:
        return "loopback"
    if ip in ipaddress.ip_network("100.64.0.0/10"):
        return "overlay"  # CGNAT range Tailscale assigns from
    if ip.is_private or ip.is_link_local:
        return "lan"
    if ip.is_global:
        return "public"
    return "unknown"


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            parsed = datetime.strptime(text.replace("+00:00", "+0000")
                                       .replace("Z", "Z"), fmt)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _relayed_value(value) -> bool | None:
    """Normalise relayed flags; anything unobserved is None (fail closed)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "relayed"):
            return True
        if low in ("false", "0", "no", "direct"):
            return False
    return None


class Facts:
    """Normalised, distrustful view of one evidence bundle."""

    def __init__(self, bundle: dict):
        self.bundle = bundle if isinstance(bundle, dict) else {}
        b = self.bundle
        self.errors: list[str] = []
        if not isinstance(bundle, dict):
            self.errors.append("bundle_not_a_json_object")
        self.synthetic = b.get("synthetic") is True
        self.live_ok = b.get("live_trading_authorized") is False
        if not self.live_ok:
            self.errors.append("live_trading_authorized_not_false")
        if b.get("paper_only") is False:
            self.errors.append("paper_only_false")

        hosts = b.get("hosts") if isinstance(b.get("hosts"), list) else []
        self.hosts = [h for h in hosts if isinstance(h, dict)]
        host = b.get("host") if isinstance(b.get("host"), dict) else {}
        self.host_ids = {str(h.get("host_id") or h.get("hostname") or "")
                         for h in self.hosts} - {""}
        if host.get("hostname"):
            self.host_ids.add(str(host["hostname"]))
        fingerprints = {str(h.get("host_fingerprint") or
                            h.get("host_fingerprint_commitment") or "")
                        for h in self.hosts} - {""}
        self.distinct_hosts = max(len(self.host_ids), len(fingerprints))

        self.peer_ids: set[str] = set()
        if isinstance(b.get("peer_id"), str) and b["peer_id"]:
            self.peer_ids.add(b["peer_id"])
        for h in self.hosts:
            if isinstance(h.get("peer_id"), str) and h["peer_id"]:
                self.peer_ids.add(h["peer_id"])
        bootstrap = b.get("bootstrap_peer") or ""
        match = _PEER_IN_ADDR.search(bootstrap) if isinstance(bootstrap, str) else None
        self.bootstrap_peer_id = match.group(1) if match else None
        if self.bootstrap_peer_id:
            self.peer_ids.add(self.bootstrap_peer_id)

        connections = b.get("connections")
        self.connections = [c for c in connections if isinstance(c, dict)] \
            if isinstance(connections, list) else []
        for conn in self.connections:
            for key in ("from_peer_id", "to_peer_id", "relay_peer_id"):
                if isinstance(conn.get(key), str) and conn[key]:
                    self.peer_ids.add(conn[key])

        # Network class: most restrictive of claim vs every address seen.
        claimed = _CLAIMED_CLASS.get(str(b.get("classification") or ""), None)
        addresses = [bootstrap, b.get("listener_address") or ""]
        addresses += [str(c.get("address") or c.get("remote_address") or "")
                      for c in self.connections]
        addresses += [str(h.get("address") or "") for h in self.hosts]
        derived = [_addr_network_class(a) for a in addresses]
        derived = [d for d in derived if d]
        candidates = derived + ([claimed] if claimed else [])
        self.network_class = (min(candidates, key=_CLASS_RANK.__getitem__)
                              if candidates else "unknown")
        self.claimed_class = claimed

        count = b.get("peer_connected_count")
        self.connected = (isinstance(count, int) and not isinstance(count, bool)
                          and count > 0) or bool(self.connections)
        if b.get("result") in ("peer-not-connected", "fail"):
            self.connected = False
        self.relayed_values = [_relayed_value(c.get("relayed"))
                               for c in self.connections]
        single_relayed = _relayed_value(b.get("connection_relayed"))
        if single_relayed is not None or not self.connections:
            self.relayed_values.append(single_relayed)

        self.git_heads = {str(v) for v in
                          [b.get("git_head"), b.get("commit_sha")] +
                          [h.get("git_head") or h.get("commit_sha")
                           for h in self.hosts] if v}
        self.binary_shas = {str(v) for v in
                            [b.get("binary_sha256")] +
                            [h.get("binary_sha256") for h in self.hosts] if v}
        self.started = _parse_ts(b.get("captured_at_utc") or b.get("started_at_utc")
                                 or b.get("start_utc"))
        self.ended = _parse_ts(b.get("ended_at_utc") or b.get("end_utc"))
        envelope = b.get("envelope") if isinstance(b.get("envelope"), dict) else {}
        self.envelope_match = (
            envelope.get("digest_match") is True
            or (isinstance(envelope.get("published_sha256"), str)
                and envelope.get("published_sha256") ==
                envelope.get("received_sha256")
                and bool(_SHA256.fullmatch(envelope["published_sha256"])))
            or b.get("envelope_digest_match") is True)

    def common_errors(self) -> list[str]:
        errors = list(self.errors)
        if not self.git_heads or not all(_SHA40.fullmatch(g)
                                         for g in self.git_heads):
            errors.append("git_head_missing_or_not_sha40")
        elif len(self.git_heads) > 1:
            errors.append("git_head_differs_across_hosts")
        if not self.binary_shas or not all(_SHA256.fullmatch(s)
                                           for s in self.binary_shas):
            errors.append("binary_sha256_missing_or_not_sha256")
        elif len(self.binary_shas) > 1:
            errors.append("binary_sha256_differs_across_hosts")
        if self.started is None:
            errors.append("timestamp_missing_or_unparseable")
        if self.ended is not None and self.started is not None \
                and self.ended < self.started:
            errors.append("end_timestamp_before_start")
        if not self.peer_ids:
            errors.append("peer_id_missing")
        return errors

    def cross_host_errors(self, min_hosts: int = 2,
                          min_peers: int = 2) -> list[str]:
        errors = []
        if self.network_class in ("single-node", "unknown") \
                or not self.connected:
            errors.append("single_node_or_no_connection_observed")
        if self.network_class == "loopback":
            errors.append("loopback_is_not_cross_host")
        if len(self.peer_ids) < min_peers:
            errors.append("distinct_peer_ids_missing")
        # A single-bundle capture names one host; the remote peer id is the
        # second identity. Multi-host bundles must name distinct hosts.
        if self.hosts and self.distinct_hosts < min_hosts:
            errors.append("distinct_host_identity_missing")
        if not self.hosts and not self.host_ids:
            errors.append("host_identity_missing")
        return errors

    def public_path_errors(self, row: int) -> list[str]:
        if row in _PUBLIC_ONLY_ROWS and self.network_class != "public":
            return [f"row{row}_requires_public_internet_path_"
                    f"got_{self.network_class}"]
        return []

    def nat_hosts(self) -> int:
        return sum(1 for h in self.hosts
                   if str(h.get("nat_type") or "").lower() in _NAT_TYPES)


def _row(facts: Facts, row: int) -> tuple[bool, list[str]]:
    b = facts.bundle
    errors = facts.common_errors() + facts.public_path_errors(row)
    if row == 1:
        errors += facts.cross_host_errors()
        if facts.network_class == "lan":
            errors.append("lan_is_not_a_reachable_cross_host_listener")
        if any(v is not False for v in facts.relayed_values):
            errors.append("direct_connection_relayed_flag_not_false")
        if not (facts.envelope_match or facts.bootstrap_peer_id
                or facts.connections):
            errors.append("envelope_or_remote_peer_evidence_missing")
    elif row == 2:
        errors += facts.cross_host_errors()
        ssh = b.get("ssh") if isinstance(b.get("ssh"), dict) else {}
        if not (ssh.get("target") or b.get("ssh_target")):
            errors.append("ssh_target_missing")
        exit_code = ssh.get("exit_code", b.get("exit_code"))
        if exit_code != 0 or isinstance(exit_code, bool):
            errors.append("ssh_exchange_exit_code_not_zero")
        if not facts.envelope_match:
            errors.append("envelope_digest_match_missing")
    elif row == 3:
        errors += facts.cross_host_errors()
        if not any(v is True for v in facts.relayed_values):
            errors.append("circuit_relay_connection_not_observed")
        relay_peers = {c.get("relay_peer_id") for c in facts.connections} - {None, ""}
        if not relay_peers:
            errors.append("relay_peer_id_missing")
        if facts.nat_hosts() < 1:
            errors.append("nat_type_not_declared_for_any_host")
        if b.get("e2ee_enabled") is not True:
            errors.append("e2ee_not_enabled_relay_must_not_read_payload")
        if not facts.envelope_match:
            errors.append("envelope_digest_match_missing")
    elif row == 4:
        errors += facts.cross_host_errors()
        if facts.nat_hosts() < 2:
            errors.append("both_hosts_must_declare_nat")
        if b.get("relay_reservation") is not True:
            errors.append("relay_reservation_not_observed")
        if b.get("direct_connection_upgrade") is not True \
                and b.get("dcutr_upgrade") is not True:
            errors.append("dcutr_direct_upgrade_not_observed")
        if any(v is not False for v in facts.relayed_values):
            errors.append("final_connection_not_direct")
        if not facts.envelope_match:
            errors.append("envelope_digest_match_missing")
    elif row == 5:
        errors += facts.cross_host_errors(min_hosts=3, min_peers=3)
        if facts.distinct_hosts < 3:
            errors.append("mesh_requires_3_distinct_hosts")
        deliveries = b.get("deliveries")
        deliveries = [d for d in deliveries if isinstance(d, dict)] \
            if isinstance(deliveries, list) else []
        publishers = {d.get("publisher_peer_id") for d in deliveries} - {None, ""}
        complete = len(publishers) >= 3 and all(
            len({r for r in (d.get("received_by_peer_ids") or [])
                 if r != d.get("publisher_peer_id")}) >= 2
            and d.get("digest_match") is True for d in deliveries)
        if not complete:
            errors.append("mesh_delivery_matrix_incomplete")
        if b.get("duplicates_accepted") != 0 \
                or isinstance(b.get("duplicates_accepted"), bool):
            errors.append("duplicate_acceptance_not_recorded_as_zero")
    elif row == 6:
        errors += facts.cross_host_errors()
        soak = b.get("soak") if isinstance(b.get("soak"), dict) else {}
        for field in ("peers", "messages", "duration_seconds",
                      "loss_count", "latency_ms", "thresholds"):
            if soak.get(field) is None:
                errors.append(f"soak_{field}_missing")
        if soak.get("thresholds_met") is not True:
            errors.append("soak_thresholds_not_recorded_as_met")
        if b.get("measurement_class") not in (
                "operator_attested_real_multi_host", "cross_host"):
            errors.append("soak_measurement_class_not_real_multi_host")
    elif row == 7:
        errors += facts.cross_host_errors()
        outage = b.get("outage") if isinstance(b.get("outage"), dict) else {}
        if outage.get("traffic_during_outage") is not True:
            errors.append("traffic_during_outage_not_observed")
        for field in ("delivered_during_outage", "lost_during_outage",
                      "recovery_seconds", "replay_rejected_after_restart"):
            if outage.get(field) is None:
                errors.append(f"outage_{field}_missing")
        if outage.get("replay_rejected_after_restart") is not True:
            errors.append("replay_not_rejected_after_restart")
    elif row == 8:
        errors += facts.cross_host_errors()
        rev = b.get("revocation") if isinstance(b.get("revocation"), dict) else {}
        if rev.get("revoked_peer_rejected_on_other_host") is not True:
            errors.append("revoked_peer_rejection_on_other_host_missing")
        if rev.get("rotated_key_admitted") is not True:
            errors.append("rotated_key_admission_missing")
        if rev.get("old_key_rejected") is not True:
            errors.append("old_key_rejection_missing")
        if not rev.get("revoked_peer_id") or \
                rev.get("revoked_peer_id") not in facts.peer_ids:
            errors.append("revoked_peer_id_missing_or_unknown")
    # Deduplicate, keep order.
    seen: set[str] = set()
    unique = [e for e in errors if not (e in seen or seen.add(e))]
    return not unique, unique


def evaluate(bundle: dict, allow_synthetic: bool = False) -> dict:
    """Return per-row verdicts; credited rows are scope-limited, not acceptance."""
    facts = Facts(bundle)
    rows = {}
    for row in sorted(ROW_NAMES):
        credited, reasons = _row(facts, row)
        if facts.synthetic and not allow_synthetic:
            credited = False
            reasons = ["synthetic_fixture_not_real_evidence"] + reasons
        rows[str(row)] = {
            "name": ROW_NAMES[row],
            "credited": credited,
            "scope": (facts.network_class if credited else None),
            "reasons_not_credited": [] if credited else reasons,
        }
    claimed = facts.bundle.get("claimed_rows")
    overclaimed = []
    if isinstance(claimed, list):
        overclaimed = [r for r in claimed
                       if str(r) in rows and not rows[str(r)]["credited"]]
    return {
        "schema": "osiris.second-host-matrix-verdict.v1",
        "network_class_derived": facts.network_class,
        "classification_claimed": facts.claimed_class,
        "synthetic": facts.synthetic,
        "live_trading_authorized": False,
        "credited_rows": [int(r) for r, v in rows.items() if v["credited"]],
        "overclaimed_rows": overclaimed,
        "rows": rows,
        "note": ("Crediting a row judges evidence scope only; #366/#405 "
                 "acceptance still requires independent hosts and "
                 "independent bundle review (runbook §4)."),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", help="evidence bundle JSON path")
    parser.add_argument("--require-rows", default="",
                        help="comma-separated matrix rows that must credit")
    parser.add_argument("--allow-synthetic", action="store_true",
                        help="test fixtures only; never for real evidence")
    args = parser.parse_args(argv)
    try:
        bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"unreadable evidence bundle: {exc}", file=sys.stderr)
        return 2
    verdict = evaluate(bundle, allow_synthetic=args.allow_synthetic)
    print(json.dumps(verdict, indent=2, sort_keys=True))
    required = [r.strip() for r in args.require_rows.split(",") if r.strip()]
    missing = [r for r in required
               if not verdict["rows"].get(r, {}).get("credited")]
    if verdict["overclaimed_rows"]:
        print(f"bundle overclaims rows: {verdict['overclaimed_rows']}",
              file=sys.stderr)
        return 1
    if missing:
        print(f"required rows not credited: {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
