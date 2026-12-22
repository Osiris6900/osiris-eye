#!/usr/bin/env python3
"""Sustained encrypted receipt delivery + relay failure/recovery, same host.

Topology (three real OS processes on ONE host, loopback only):

    sender core node -> Circuit Relay v2 -> recipient core node

Phase 1 (sustained): publish N recipient-addressed E2EE observations one at
a time through the relay; every message must produce the recipient's exact
decrypted payload digest, a signed delivery receipt, and the sender's
authenticated ``observation_delivery_acknowledged`` for the same message_id
and envelope digest before the next message is sent.

Phase 2 (relay failure): kill the relay process. The sender/recipient
circuit must drop, and a probe published during the outage must NOT be
acknowledged (it is either deferred by GossipSub or published-but-
unconfirmed; neither is delivery).

Phase 3 (recovery): restart the relay with the same identity on the same
loopback port. The recipient must re-reserve, the sender must re-dial the
circuit, and a further M messages must each be receipt-acknowledged exactly
as in phase 1, with every sender/recipient connection relayed.

Scope honesty: this is same-host multi-process evidence only. It does NOT
establish independent-host delivery, public-internet NAT traversal, DCUtR,
relay diversity, or production uptime, and it promotes no release gate.
PAPER-ONLY: synthetic observations, ``live_trading_authorized=false``.

Build first: cargo build --release --manifest-path
services/p2p-node/Cargo.toml --bins
"""

from __future__ import annotations

import argparse
from collections import deque
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
RECEIPT_TOPIC = "osiris/e2ee/receipts/1"


def find_binaries(binary_dir: Path | None) -> tuple[Path, Path]:
    candidates = [binary_dir] if binary_dir else [
        ROOT / "target" / "release",
        ROOT / "services" / "p2p-node" / "target" / "release",
    ]
    for directory in candidates:
        node, relay = directory / "osiris-p2p-node", directory / "relay"
        if node.is_file() and relay.is_file():
            return node.resolve(), relay.resolve()
    raise FileNotFoundError(
        "core node and relay binaries missing; build with cargo build --release "
        "--manifest-path services/p2p-node/Cargo.toml --bins"
    )


def binary_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_revision() -> dict:
    try:
        revision = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=ROOT, check=True, capture_output=True, text=True, timeout=5,
        ).stdout
        return {"source_revision": revision, "source_dirty": bool(status)}
    except (OSError, subprocess.SubprocessError):
        return {"source_revision": None, "source_dirty": None}


def fields(line: str) -> dict[str, str]:
    return dict(token.split("=", 1) for token in line.split() if "=" in token)


def free_loopback_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Process:
    """Bounded log collection for one directly launched OS process."""

    def __init__(self, name: str, binary: Path, env: dict[str, str]):
        self.name = name
        self.proc = subprocess.Popen(
            [str(binary)], cwd=ROOT, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", bufsize=1,
        )
        self.history: deque[str] = deque(maxlen=20000)
        self.events: queue.Queue[str] = queue.Queue(maxsize=20000)
        self.lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            line = raw.rstrip()
            with self.lock:
                self.history.append(line)
            print(f"[{self.name}] {line}", flush=True)
            try:
                self.events.put_nowait(line)
            except queue.Full:
                pass

    def logs(self) -> list[str]:
        with self.lock:
            return list(self.history)

    def count(self, predicate) -> int:
        return sum(1 for line in self.logs() if predicate(line))

    def wait_for_count(self, predicate, count: int, timeout: float,
                       description: str) -> str:
        """Wait until at least ``count`` lines match; return the count-th."""
        deadline = time.monotonic() + timeout
        while True:
            matches = [line for line in self.logs() if predicate(line)]
            if len(matches) >= count:
                return matches[count - 1]
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"{self.name} exited {self.proc.returncode} before {description}"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"{self.name}: timed out waiting for {description} "
                    f"(saw {len(matches)}/{count})"
                )
            try:
                self.events.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                pass

    def prefix(self, prefix: str, timeout: float) -> str:
        return self.wait_for_count(
            lambda line: line.startswith(prefix), 1, timeout, prefix)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        self.reader.join(timeout=1)
        if self.proc.stdout is not None:
            self.proc.stdout.close()


def core_environment(base: dict[str, str], tmp: Path, name: str) -> dict[str, str]:
    return base | {
        "OSIRIS_NODE_KEY": str(tmp / f"{name}.identity"),
        "OSIRIS_TRANSPORT_KEY": str(tmp / f"{name}.transport"),
        "OSIRIS_TRANSPORT_KEY_EPOCH": "1",
        "OSIRIS_REPLAY_CACHE": str(tmp / f"{name}.replay"),
        "OSIRIS_PEER_KEY_STORE": str(tmp / f"{name}.peer-keys.sqlite3"),
        "OSIRIS_PEER_CACHE": str(tmp / f"{name}.peer-cache.sqlite3"),
        "OSIRIS_PEER_CACHE_DIAL_ON_START": "0",
        "OSIRIS_BOOTSTRAP_SEED_URL": "off",
        "OSIRIS_HEALTH_HTTP_ADDR": "127.0.0.1:0",
        "OSIRIS_HEALTH_INTERVAL_SECS": "1",
        "OSIRIS_LISTEN_ADDR": "/ip4/127.0.0.1/tcp/0",
        "OSIRIS_MDNS_ENABLED": "0",
        "OSIRIS_UPNP_ENABLED": "0",
        "OSIRIS_AUTONAT_ENABLED": "0",
        "OSIRIS_AUTO_RELAY": "0",
        "OSIRIS_HOLE_PUNCH_ENABLED": "0",
        # Without this, DHT/bootstrap dials use identify-learned direct
        # loopback addresses after a relay outage and silently convert
        # the circuit to a direct same-host connection (observed
        # 2026-12-22), masking relay failure/recovery.
        "OSIRIS_RELAY_ONLY": "1",
        "OSIRIS_MAX_OBSERVATION_AGE_SECS": "300",
        "OSIRIS_E2EE_ENABLED": "1",
        "OSIRIS_DELIVERY_RECEIPTS": "1",
        # Fastest supported reconnect tick so relay recovery is observable
        # inside the harness budget; production default is unchanged.
        "OSIRIS_BOOTSTRAP_RECONNECT_INTERVAL_SECS": "5",
    }


def latency_summary(values: list[float]) -> dict:
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]
    return {
        "count": len(values),
        "min_ms": round(ordered[0], 1),
        "median_ms": round(statistics.median(values), 1),
        "p95_ms": round(p95, 1),
        "max_ms": round(ordered[-1], 1),
    }


class Harness:
    def __init__(self, args, evidence: dict):
        self.args = args
        self.evidence = evidence
        self.processes: list[Process] = []
        self.payloads: list[str] = []
        self.message_ids: list[str] = []
        self.published_seen = 0
        self.deferred_seen = 0

    def publish(self, sender: Process, recipient_peer: str, phase: str,
                sequence: int) -> dict:
        payload = f"sustained-relay-receipt-{phase}-{sequence}-{uuid.uuid4().hex}"
        self.payloads.append(payload)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        observation = {
            "schema": "osiris.observation.v1",
            "instrument": "P2P-SUSTAINED-RELAY-RECEIPT",
            "observed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "provider": "synthetic-sustained-relay-receipts",
            "payload": payload,
            "payload_sha256": digest,
        }
        assert sender.proc.stdin is not None
        started = time.monotonic()
        sender.proc.stdin.write(json.dumps(observation) + "\n")
        sender.proc.stdin.flush()
        return {"payload": payload, "digest": digest, "started": started}

    def wait_published(self, sender: Process, recipient_peer: str) -> dict:
        self.published_seen += 1
        line = sender.wait_for_count(
            lambda item: item.startswith(
                f"encrypted_observation_published recipient={recipient_peer} "),
            self.published_seen, self.args.timeout,
            "tracked encrypted publication")
        parsed = fields(line)
        assert parsed.get("receipts_tracked") == "true", parsed
        assert len(parsed.get("envelope_sha256", "")) == 64, parsed
        self.message_ids.append(parsed["message_id"])
        return parsed

    def publish_and_ack(self, sender: Process, recipient: Process,
                        sender_peer: str, recipient_peer: str,
                        phase: str, sequence: int) -> float:
        probe = self.publish(sender, recipient_peer, phase, sequence)
        published = self.wait_published(sender, recipient_peer)
        message_id = published["message_id"]
        envelope = published["envelope_sha256"]
        recipient.wait_for_count(
            lambda line: line.startswith("encrypted_observation_received ")
            and fields(line).get("payload_sha256") == probe["digest"],
            1, self.args.timeout, f"{phase} #{sequence} exact decrypted digest")
        receipt = fields(recipient.wait_for_count(
            lambda line: line.startswith("delivery_receipt_published ")
            and fields(line).get("message_id") == message_id,
            1, self.args.timeout, f"{phase} #{sequence} signed receipt"))
        assert receipt.get("sender") == sender_peer, receipt
        assert receipt.get("recipient") == recipient_peer, receipt
        assert receipt.get("envelope_sha256") == envelope, receipt
        ack = fields(sender.wait_for_count(
            lambda line: line.startswith("observation_delivery_acknowledged ")
            and fields(line).get("message_id") == message_id,
            1, self.args.timeout, f"{phase} #{sequence} sender acknowledgement"))
        assert ack.get("recipient") == recipient_peer, ack
        assert ack.get("envelope_sha256") == envelope, ack
        assert ack.get("admission") == "validated_decrypted_replay_recorded", ack
        return (time.monotonic() - probe["started"]) * 1000.0

    def run_phase(self, sender, recipient, sender_peer, recipient_peer,
                  phase: str, count: int) -> dict:
        latencies = []
        started = time.monotonic()
        for sequence in range(1, count + 1):
            latencies.append(self.publish_and_ack(
                sender, recipient, sender_peer, recipient_peer, phase, sequence))
        return {
            "messages": count,
            "acknowledged": count,
            "duration_seconds": round(time.monotonic() - started, 3),
            "ack_latency": latency_summary(latencies),
        }

    def check_refused_configuration(self, node_binary, base, tmp) -> None:
        result = subprocess.run(
            [str(node_binary)], cwd=ROOT,
            env=core_environment(base, tmp, "invalid-relay-only") | {
                "OSIRIS_RELAY_ONLY": "enabled",
            },
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, timeout=15, check=False)
        assert result.returncode != 0, "invalid OSIRIS_RELAY_ONLY accepted"
        assert "OSIRIS_RELAY_ONLY" in result.stdout, result.stdout

    def run(self) -> None:
        node_binary, relay_binary = find_binaries(self.args.binary_dir)
        self.evidence.update(source_revision())
        self.evidence["core_binary_sha256"] = binary_digest(node_binary)
        self.evidence["relay_binary_sha256"] = binary_digest(relay_binary)
        base = {name: value for name, value in os.environ.items()
                if not name.startswith("OSIRIS_")}
        relay_port = free_loopback_port()
        with tempfile.TemporaryDirectory(prefix="osiris-sustained-relay-") as raw:
            tmp = Path(raw)
            try:
                self.check_refused_configuration(node_binary, base, tmp)
                relay_env = base | {
                    "OSIRIS_RELAY_SERVER_ENABLED": "true",
                    "OSIRIS_RELAY_LISTEN_ADDR": f"/ip4/127.0.0.1/tcp/{relay_port}",
                    "OSIRIS_RELAY_NODE_KEY": str(tmp / "relay.identity"),
                }
                relay = Process("relay", relay_binary, relay_env)
                self.processes.append(relay)
                relay_address = relay.prefix(
                    "relay_listening=", self.args.timeout).split("=", 1)[1]
                relay_peer = relay_address.rsplit("/p2p/", 1)[1]

                recipient = Process(
                    "recipient", node_binary,
                    core_environment(base, tmp, "recipient") | {
                        "OSIRIS_RELAY_ADDRESS": relay_address,
                    })
                self.processes.append(recipient)
                recipient_peer = recipient.prefix(
                    "peer_id=", self.args.timeout).split("=", 1)[1]
                recipient.prefix("relay_reservation_accepted=true",
                                 self.args.timeout)
                circuit = f"{relay_address}/p2p-circuit/p2p/{recipient_peer}"

                sender = Process(
                    "sender", node_binary,
                    core_environment(base, tmp, "sender") | {
                        "OSIRIS_BOOTSTRAP_PEERS": circuit,
                        "OSIRIS_E2EE_RECIPIENTS": recipient_peer,
                    })
                self.processes.append(sender)
                sender_peer = sender.prefix(
                    "peer_id=", self.args.timeout).split("=", 1)[1]
                for process in (sender, recipient):
                    process.prefix("relay_only_enabled=true", self.args.timeout)
                    process.wait_for_count(
                        lambda line: line.startswith("delivery_receipts_enabled=true ")
                        and fields(line).get("receipt_topic") == RECEIPT_TOPIC,
                        1, self.args.timeout, "receipt opt-in state")
                sender.wait_for_count(
                    lambda line: line.startswith(
                        f"peer_connection_path peer={recipient_peer} ")
                    and "relayed=true" in line,
                    1, self.args.timeout, "sender relayed connection")
                recipient.wait_for_count(
                    lambda line: line.startswith(
                        f"peer_connection_path peer={sender_peer} ")
                    and "relayed=true" in line,
                    1, self.args.timeout, "recipient relayed connection")
                for process, peer in ((sender, recipient_peer),
                                      (recipient, sender_peer)):
                    process.wait_for_count(
                        lambda line, peer=peer: line.startswith(
                            f"key_binding_accepted peer={peer} ")
                        and "durable=true" in line,
                        1, self.args.timeout, "durable signed key binding")
                # Topic joins settle before the first sustained message.
                time.sleep(2)

                self.evidence.update({
                    "relay_peer_id": relay_peer,
                    "sender_peer_id": sender_peer,
                    "recipient_peer_id": recipient_peer,
                })
                self.evidence["phase1_sustained"] = self.run_phase(
                    sender, recipient, sender_peer, recipient_peer,
                    "sustained", self.args.messages)

                # ---- Phase 2: relay failure ---------------------------
                outage_started = time.monotonic()
                relay.stop()
                self.processes.remove(relay)
                sender.wait_for_count(
                    lambda line: line.startswith(
                        f"peer_disconnected={recipient_peer} "),
                    1, self.args.timeout, "sender circuit drop after relay kill")
                recipient.wait_for_count(
                    lambda line: line.startswith(f"peer_disconnected={relay_peer} "),
                    1, self.args.timeout, "recipient relay drop after relay kill")
                probe = self.publish(sender, recipient_peer, "outage", 1)
                # Either GossipSub defers (no mesh peers) or the publish is
                # accepted locally and stays unconfirmed. Both are honest
                # non-delivery; an acknowledgement would be a failure.
                deadline = time.monotonic() + self.args.outage_seconds
                outcome = "no_publish_event_observed"
                outage_message_id = None
                while time.monotonic() < deadline:
                    published = [line for line in sender.logs() if line.startswith(
                        f"encrypted_observation_published recipient={recipient_peer} ")]
                    if len(published) > self.published_seen:
                        self.published_seen = len(published)
                        outage_message_id = fields(published[-1])["message_id"]
                        self.message_ids.append(outage_message_id)
                        outcome = "published_but_unconfirmed"
                    deferred = sender.count(lambda line: line.startswith(
                        "encrypted_observation_deferred "))
                    if deferred > self.deferred_seen:
                        self.deferred_seen = deferred
                        outcome = "publish_deferred_no_mesh"
                    time.sleep(0.1)
                acked_during_outage = any(
                    line.startswith("observation_delivery_acknowledged ")
                    and (outage_message_id is None
                         or fields(line).get("message_id") == outage_message_id)
                    for line in sender.logs()
                    if outage_message_id is not None)
                received_during_outage = recipient.count(
                    lambda line: line.startswith("encrypted_observation_received ")
                    and fields(line).get("payload_sha256") == probe["digest"]) > 0
                if acked_during_outage or received_during_outage:
                    raise AssertionError(
                        "outage probe was delivered/acknowledged with relay down: "
                        f"acked={acked_during_outage} received={received_during_outage}")
                self.evidence["phase2_relay_failure"] = {
                    "relay_killed": True,
                    "circuit_dropped_sender_side": True,
                    "circuit_dropped_recipient_side": True,
                    "outage_probe_outcome": outcome,
                    "outage_probe_acknowledged_during_outage": False,
                    "outage_probe_received_during_outage": False,
                    "outage_observation_seconds": self.args.outage_seconds,
                }

                # ---- Phase 3: relay recovery --------------------------
                relay2 = Process("relay-restarted", relay_binary, relay_env)
                self.processes.append(relay2)
                relay2_address = relay2.prefix(
                    "relay_listening=", self.args.timeout).split("=", 1)[1]
                relay2_peer = relay2_address.rsplit("/p2p/", 1)[1]
                if relay2_peer != relay_peer:
                    raise AssertionError(
                        f"restarted relay identity changed: {relay_peer} -> {relay2_peer}")
                recipient.wait_for_count(
                    lambda line: line.startswith("relay_reservation_accepted=true"),
                    2, self.args.recovery_timeout,
                    "recipient re-reservation after relay restart")
                sender.wait_for_count(
                    lambda line: line.startswith(
                        f"peer_connection_path peer={recipient_peer} ")
                    and "relayed=true" in line,
                    2, self.args.recovery_timeout,
                    "sender relayed reconnection after relay restart")
                recovery_seconds = time.monotonic() - outage_started
                # GossipSub subscription/mesh re-formation after reconnect.
                time.sleep(2)
                self.evidence["phase3_recovery"] = {
                    "relay_restarted_same_identity": True,
                    "recipient_re_reserved": True,
                    "sender_reconnected_via_relay": True,
                    "outage_to_reconnected_seconds": round(recovery_seconds, 3),
                }
                self.evidence["phase3_recovery"].update(self.run_phase(
                    sender, recipient, sender_peer, recipient_peer,
                    "recovery", self.args.recovery_messages))

                # ---- Cross-phase invariants ---------------------------
                if len(set(self.message_ids)) != len(self.message_ids):
                    raise AssertionError("duplicate message_id across phases")
                for process, peer in ((sender, recipient_peer),
                                      (recipient, sender_peer)):
                    connections = [line for line in process.logs()
                                   if line.startswith(
                                       f"peer_connection_path peer={peer} ")]
                    if len(connections) < 2 or any(
                            "relayed=true" not in line for line in connections):
                        raise AssertionError(
                            f"{process.name}: expected >=2 relayed-only connections "
                            f"to {peer}, observed {connections}")
                leaked = [payload for payload in self.payloads
                          if any(payload in line
                                 for process in self.processes
                                 for line in process.logs())]
                if leaked:
                    raise AssertionError("observation plaintext leaked to logs")
                if any(p.proc.poll() is not None for p in self.processes):
                    raise AssertionError("a process exited before acceptance")
                direct_rejections = sum(
                    process.count(lambda line: "reason=relay_only_direct_connection" in line)
                    for process in (sender, recipient))
                # Whether a DHT dial attempts a direct connection during
                # the outage is timing-dependent; record the count rather
                # than asserting it. The invariant asserted above is that
                # every sender/recipient connection stayed relayed.
                self.evidence["relay_only_direct_rejections"] = direct_rejections
                total = self.args.messages + self.args.recovery_messages
                self.evidence.update({
                    "status": "passed",
                    "total_acknowledged": total,
                    "unique_message_ids": len(self.message_ids),
                    "checks": {
                        "sustained_all_acknowledged": True,
                        "receipt_envelope_digest_matches_ack": True,
                        "relay_failure_no_false_ack": True,
                        "relay_recovery_re_reservation": True,
                        "recovery_all_acknowledged": True,
                        "all_sender_recipient_connections_relayed": True,
                        "no_plaintext_payload_in_logs": True,
                        "mdns_upnp_autonat_auto_relay_hole_punch_disabled": True,
                        "relay_only_admission_enabled": True,
                    },
                })
            finally:
                for process in reversed(self.processes):
                    process.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary-dir", type=Path)
    parser.add_argument("--messages", type=int, default=25,
                        help="phase-1 sustained ack-gated messages (5..500)")
    parser.add_argument("--recovery-messages", type=int, default=5,
                        help="phase-3 post-recovery messages (1..100)")
    parser.add_argument("--timeout", type=float, default=60,
                        help="seconds per acceptance stage (1..180)")
    parser.add_argument("--recovery-timeout", type=float, default=150,
                        help="seconds for re-reservation/reconnection (10..600)")
    parser.add_argument("--outage-seconds", type=float, default=8,
                        help="bounded outage observation window (2..60)")
    parser.add_argument("--evidence", type=Path,
                        help="optional JSON evidence file (public metadata only)")
    args = parser.parse_args()
    if not 5 <= args.messages <= 500:
        parser.error("--messages must be between 5 and 500")
    if not 1 <= args.recovery_messages <= 100:
        parser.error("--recovery-messages must be between 1 and 100")
    if not 1 <= args.timeout <= 180:
        parser.error("--timeout must be between 1 and 180")
    if not 10 <= args.recovery_timeout <= 600:
        parser.error("--recovery-timeout must be between 10 and 600")
    if not 2 <= args.outage_seconds <= 60:
        parser.error("--outage-seconds must be between 2 and 60")
    evidence = {
        "schema": "osiris.p2p.sustained-relay-receipts.v1",
        "run_id": uuid.uuid4().hex,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "failed",
        "scope": "same-host-multi-process-loopback",
        "independent_hosts_verified": False,
        "public_nat_verified": False,
        "paper_only": True,
        "live_trading_authorized": False,
    }
    exit_code = 0
    try:
        Harness(args, evidence).run()
    except (OSError, RuntimeError, TimeoutError, AssertionError) as error:
        evidence["error"] = str(error)
        print(f"FAIL: {error}", file=sys.stderr, flush=True)
        exit_code = 1
    finally:
        evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
        if args.evidence:
            args.evidence.parent.mkdir(parents=True, exist_ok=True)
            args.evidence.write_text(
                json.dumps(evidence, sort_keys=True, indent=2) + "\n",
                encoding="utf-8")
        print(f"SUSTAINED_RELAY_RECEIPTS_EVIDENCE="
              f"{json.dumps(evidence, sort_keys=True)}", flush=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
