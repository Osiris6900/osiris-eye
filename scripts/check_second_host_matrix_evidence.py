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
* ``live_trading_authorized`` must be exactly ``false`` (PAPER-ONLY),
  at the top level and in every nested object; placeholder all-same-
  character commit/binary digests and future timestamps credit nothing.
* Numeric rows are checked arithmetically, not by attestation alone:
  soak peers/messages/duration/loss/latency must be finite, in range,
  and satisfy every recognised threshold recorded in the bundle;
  outage delivered/lost/recovery counts must be non-negative and
  internally consistent. Host identity must be coherent: one peer id
  or host fingerprint cannot be presented as several distinct hosts,
  a relay cannot be one of the endpoints it relays for, and mesh
  deliveries must name exactly the declared host peers.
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
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False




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


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value) -> bool:
    return (isinstance(value, (int, float))
            and not isinstance(value, bool) and _finite(value))


def _placeholder_hex(value: str) -> bool:
    return len(set(value)) == 1


def _nested_safety_errors(node, depth: int = 0) -> list[str]:
    """PAPER-ONLY flags anywhere in the bundle must stay fail-closed."""
    if depth > 12:
        return ["bundle_nesting_too_deep"]
    errors: list[str] = []
    if isinstance(node, dict):
        if "live_trading_authorized" in node \
                and node["live_trading_authorized"] is not False:
            errors.append("nested_live_trading_authorized_not_false")
        if node.get("paper_only") is False:
            errors.append("nested_paper_only_false")
        if "external_order_count" in node \
                and node["external_order_count"] != 0:
            errors.append("external_order_count_not_zero")
        for value in node.values():
            errors += _nested_safety_errors(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            errors += _nested_safety_errors(value, depth + 1)
    return errors


class Facts:
    """Normalised, distrustful view of one evidence bundle."""

    def __init__(self, bundle: dict, now: datetime | None = None):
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
        self.errors += _nested_safety_errors(b)
        self.now = now or datetime.now(timezone.utc)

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
        # One physical identity cannot be renamed into several hosts:
        # key each host entry by fingerprint when present, else host id.
        identity_keys = set()
        self.identity_errors: list[str] = []
        seen_peer_hosts: dict[str, str] = {}
        seen_fingerprint_ids: dict[str, str] = {}
        seen_id_fingerprints: dict[str, str] = {}
        self.host_peer_ids: list[str] = []
        for h in self.hosts:
            host_id = str(h.get("host_id") or h.get("hostname") or "")
            fingerprint = str(h.get("host_fingerprint") or
                              h.get("host_fingerprint_commitment") or "")
            peer_id = h.get("peer_id") if isinstance(
                h.get("peer_id"), str) else ""
            if peer_id:
                self.host_peer_ids.append(peer_id)
                owner = seen_peer_hosts.setdefault(peer_id, host_id)
                if host_id and owner and owner != host_id:
                    self.identity_errors.append(
                        "same_peer_id_on_multiple_hosts")
            if fingerprint and host_id:
                owner = seen_fingerprint_ids.setdefault(fingerprint, host_id)
                if owner != host_id:
                    self.identity_errors.append(
                        "same_host_fingerprint_multiple_host_ids")
                bound = seen_id_fingerprints.setdefault(host_id, fingerprint)
                if bound != fingerprint:
                    self.identity_errors.append(
                        "same_host_id_multiple_fingerprints")
            identity_keys.add(fingerprint or host_id)
        identity_keys.discard("")
        self.distinct_hosts = len(identity_keys) if self.hosts else \
            len(self.host_ids)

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
        elif any(_placeholder_hex(g) for g in self.git_heads):
            errors.append("git_head_placeholder_digest")
        if not self.binary_shas or not all(_SHA256.fullmatch(s)
                                           for s in self.binary_shas):
            errors.append("binary_sha256_missing_or_not_sha256")
        elif len(self.binary_shas) > 1:
            errors.append("binary_sha256_differs_across_hosts")
        elif any(_placeholder_hex(v) for v in self.binary_shas):
            errors.append("binary_sha256_placeholder_digest")
        errors += self.identity_errors
        if self.started is None:
            errors.append("timestamp_missing_or_unparseable")
        if self.ended is not None and self.started is not None \
                and self.ended < self.started:
            errors.append("end_timestamp_before_start")
        skew = timedelta(seconds=300)
        if self.started is not None and self.started > self.now + skew:
            errors.append("start_timestamp_in_future")
        if self.ended is not None and self.ended > self.now + skew:
            errors.append("end_timestamp_in_future")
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
        ssh_target = str(ssh.get("target") or b.get("ssh_target") or "")
        if not ssh_target:
            errors.append("ssh_target_missing")
        elif any(mark in ssh_target.lower() for mark in
                 ("localhost", "127.0.0.1", "[::1]", "@::1")):
            errors.append("ssh_target_is_loopback_not_cross_host")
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
        coherent_relay = any(
            _relayed_value(c.get("relayed")) is True
            and c.get("relay_peer_id")
            and c.get("from_peer_id") and c.get("to_peer_id")
            and c.get("from_peer_id") != c.get("to_peer_id")
            and c.get("relay_peer_id") not in (
                c.get("from_peer_id"), c.get("to_peer_id"))
            and c.get("relay_peer_id") not in facts.host_peer_ids
            for c in facts.connections)
        if not coherent_relay:
            errors.append(
                "relayed_connection_relay_must_be_distinct_third_peer")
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
        publishers = [d.get("publisher_peer_id") for d in deliveries]
        host_peers = set(facts.host_peer_ids)
        complete = (
            len(host_peers) >= 3
            and all(isinstance(pub, str) for pub in publishers)
            and len(publishers) == len(set(publishers))
            and set(publishers) == host_peers
            and all(
                isinstance(d.get("received_by_peer_ids"), list)
                and all(isinstance(r, str)
                        for r in d["received_by_peer_ids"])
                and len(d["received_by_peer_ids"])
                == len(set(d["received_by_peer_ids"]))
                and set(d["received_by_peer_ids"])
                == host_peers - {d.get("publisher_peer_id")}
                and d.get("digest_match") is True for d in deliveries))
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
        peers, messages = soak.get("peers"), soak.get("messages")
        duration, loss = soak.get("duration_seconds"), soak.get("loss_count")
        if not _is_int(peers) or peers < 2:
            errors.append("soak_peers_must_be_integer_at_least_2")
        if not _is_int(messages) or messages <= 0:
            errors.append("soak_messages_must_be_positive_integer")
        if not _is_num(duration) or duration <= 0:
            errors.append("soak_duration_seconds_must_be_positive")
        if not _is_int(loss) or loss < 0 or (
                _is_int(messages) and loss > messages):
            errors.append("soak_loss_count_out_of_range")
        latency = soak.get("latency_ms")
        p95 = None
        if _is_num(latency) and latency >= 0:
            p95 = float(latency)
        elif isinstance(latency, dict):
            points = [latency.get(k) for k in ("p50", "p95", "p99")]
            if all(_is_num(v) and v >= 0 for v in points) and \
                    points == sorted(points):
                p95 = float(points[1])
            else:
                errors.append("soak_latency_percentiles_invalid")
            count = latency.get("count")
            if count is not None and (not _is_int(count) or count <= 0
                                      or (_is_int(messages)
                                          and count > messages)):
                errors.append("soak_latency_count_out_of_range")
        else:
            errors.append("soak_latency_ms_invalid")
        thresholds = soak.get("thresholds")
        if not isinstance(thresholds, dict) or not thresholds:
            errors.append("soak_thresholds_must_be_nonempty_object")
        else:
            recognised = {
                "minimum_peers", "minimum_messages",
                "minimum_duration_seconds", "maximum_loss_count",
                "maximum_loss_rate", "maximum_p95_latency_ms"}
            if set(thresholds) - recognised:
                errors.append("soak_thresholds_unrecognised_keys")
            if not set(thresholds) & recognised:
                errors.append("soak_thresholds_no_recognised_bound")
            checks = [
                ("minimum_peers", peers, lambda v, bound: _is_int(v)
                 and v >= bound),
                ("minimum_messages", messages, lambda v, bound: _is_int(v)
                 and v >= bound),
                ("minimum_duration_seconds", duration,
                 lambda v, bound: _is_num(v) and v >= bound),
                ("maximum_loss_count", loss, lambda v, bound: _is_int(v)
                 and v <= bound),
                ("maximum_p95_latency_ms", p95,
                 lambda v, bound: v is not None and v <= bound),
            ]
            for key, value, ok in checks:
                if key in thresholds and (not _is_num(thresholds[key])
                                          or thresholds[key] < 0
                                          or not ok(value, thresholds[key])):
                    errors.append(f"soak_threshold_not_met_{key}")
            if "maximum_loss_rate" in thresholds:
                bound = thresholds["maximum_loss_rate"]
                if not _is_num(bound) or not 0 <= bound <= 1 or not (
                        _is_int(loss) and _is_int(messages) and messages > 0
                        and loss / messages <= bound):
                    errors.append("soak_threshold_not_met_maximum_loss_rate")
        if facts.started is not None and facts.ended is not None \
                and _is_num(duration):
            elapsed = (facts.ended - facts.started).total_seconds()
            if duration > elapsed + 60:
                errors.append("soak_duration_exceeds_bundle_timestamps")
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
        delivered = outage.get("delivered_during_outage")
        lost = outage.get("lost_during_outage")
        recovery = outage.get("recovery_seconds")
        if not _is_int(delivered) or delivered < 0:
            errors.append("outage_delivered_must_be_nonnegative_integer")
        if not _is_int(lost) or lost < 0:
            errors.append("outage_lost_must_be_nonnegative_integer")
        if _is_int(delivered) and _is_int(lost) \
                and delivered + lost <= 0:
            errors.append("outage_no_traffic_recorded")
        total = outage.get("messages_during_outage")
        if total is not None and (not _is_int(total) or not (
                _is_int(delivered) and _is_int(lost)
                and total == delivered + lost)):
            errors.append("outage_message_total_inconsistent")
        if not _is_num(recovery) or recovery < 0:
            errors.append("outage_recovery_seconds_must_be_nonnegative")
        elif facts.started is not None and facts.ended is not None:
            elapsed = (facts.ended - facts.started).total_seconds()
            if recovery > elapsed + 60:
                errors.append("outage_recovery_exceeds_bundle_timestamps")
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
                rev.get("revoked_peer_id") not in facts.host_peer_ids:
            errors.append("revoked_peer_id_missing_or_not_a_host_peer")
        rotated = rev.get("rotated_peer_id")
        if not rotated or rotated == rev.get("revoked_peer_id") \
                or rotated not in facts.peer_ids:
            errors.append("rotated_peer_id_missing_or_not_distinct")
    # Deduplicate, keep order.
    seen: set[str] = set()
    unique = [e for e in errors if not (e in seen or seen.add(e))]
    return not unique, unique


def evaluate(bundle: dict, allow_synthetic: bool = False,
             now: datetime | None = None) -> dict:
    """Return per-row verdicts; credited rows are scope-limited, not acceptance."""
    facts = Facts(bundle, now=now)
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
        for r in claimed:
            valid = (_is_int(r) and str(r) in rows) or (
                isinstance(r, str) and r in rows)
            if not valid or not rows[str(r)]["credited"]:
                overclaimed.append(r)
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
    def _no_duplicate_keys(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key: {key}")
            obj[key] = value
        return obj

    try:
        bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8"),
                            object_pairs_hook=_no_duplicate_keys)
    except (OSError, ValueError) as exc:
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
