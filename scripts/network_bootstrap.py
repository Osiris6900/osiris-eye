#!/usr/bin/env python3
"""One-command Osiris Eye network bootstrap (PAPER-ONLY).

Hayat's direction: finish the code now so that when the network is switched
on, everything completes by itself. This is that switch:

  python3 scripts/network_bootstrap.py start          # node + hooks
  python3 scripts/network_bootstrap.py start --keyless --dashboard
  python3 scripts/network_bootstrap.py local-mesh --nodes 3 --seconds 60
  python3 scripts/network_bootstrap.py plan           # resolved config only
  sh scripts/start_network.sh                         # same as start

What `start` wires together, in one supervised process group:

1. The Rust P2P node (``osiris-p2p-node``) with a durable state dir, peer
   cache (restart rejoin), mDNS discovery (LAN, on by default here) and
   bootstrap peers resolved from, in order: ``--bootstrap`` flags,
   ``OSIRIS_BOOTSTRAP_PEERS``, and ``deploy/p2p/bootstrap-peers.txt``.
   Invalid/placeholder entries are rejected and reported, never dialled.
2. The host auto-evidence hook (``host_auto_evidence.py watch``): the first
   real second-host join auto-builds the evidence bundle + issue-comment
   draft. It never posts anything and ``acceptance`` stays ``false``.
3. Optional keyless data ingest (``--keyless``): Coinbase/Kraken public
   bars into the local hash-chained archive on an interval, published to
   this node's own dashboard/status only. Keyless data is NOT licensed:
   ``relay_to_peers_authorized`` is always ``false`` and nothing keyless
   is ever broadcast to peers.
4. Optional dashboard API (``--dashboard``): uvicorn quant-api subprocess
   when importable; if it is not, status says so honestly (degraded),
   it does not pretend a dashboard is running.
5. A live status file (``<state-dir>/network-status.json``, atomic,
   refreshed every interval): node peer id, connected peers observed in
   the node log, bootstrap classification, keyless summary, evidence-hook
   state, and the honesty labels below.

`local-mesh` runs N nodes on this host (loopback) sustained for --seconds:
node 0 is the seed, the rest bootstrap from it; the run only passes when
every non-seed node observes a peer connection. It is labelled
``same_host_local_only`` with ``independent_hosts_verified=false`` and
``public_nat_verified=false`` -- a local mesh is never dressed up as
independent-host or public-NAT evidence, and no issue closes from it.

Honesty labels on every status/plan/result document:
``live_trading_authorized=false``, ``acceptance=false``,
``licensed=false`` (keyless), ``relay_to_peers_authorized=false``.
If the node binary is missing the command fails closed with build
instructions (or builds it with ``--build``); if the node exits, the
supervisor exits non-zero instead of silently idling.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
SEED_FILE = ROOT / "deploy" / "p2p" / "bootstrap-peers.txt"
SCHEMA = "osiris.network-bootstrap.v1"
_PEER_ID_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,}$")
_LOG_PEER_ID_RE = re.compile(r"^peer_id=(\S+)\s*$", re.M)
_LOG_CONNECTED_RE = re.compile(r"peer_connected=(\S+)")
_LOG_LISTENER_RE = re.compile(r"listener_ready\b.*\baddress=(\S+)")
_PLACEHOLDER_MARKERS = ("example", "replace", "placeholder", "203.0.113.")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def honesty() -> dict:
    return {
        "live_trading_authorized": False,
        "acceptance": False,
        "licensed": False,
        "relay_to_peers_authorized": False,
        "redistribution_authorized": False,
        "paper_only": True,
    }


def classify_host(host: str) -> str:
    """loopback / private_lan / overlay_cgnat / public / hostname / invalid."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "hostname" if re.fullmatch(r"[A-Za-z0-9._-]+", host or "") else "invalid"
    if ip.is_loopback:
        return "loopback"
    if ip in ipaddress.ip_network("100.64.0.0/10"):
        return "overlay_cgnat"
    if ip.is_private or ip.is_link_local:
        return "private_lan"
    if ip.is_global:
        return "public"
    return "invalid"


def parse_bootstrap_entry(entry: str) -> dict:
    """Validate one multiaddr; returns a record, never raises."""
    raw = entry.strip()
    record = {"address": raw, "valid": False, "peer_id": None,
              "host_class": "invalid", "reason": None}
    if not raw or raw.startswith("#"):
        record["reason"] = "empty_or_comment"
        return record
    lowered = raw.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        record["reason"] = "placeholder_entry_refused"
        return record
    parts = [p for p in raw.split("/") if p]
    # /ip4/<host>/tcp/<port>/p2p/<peer-id>  (circuit forms end the same way)
    if len(parts) < 6 or parts[-2] != "p2p":
        record["reason"] = "must_end_with_/p2p/<peer-id>"
        return record
    peer_id = parts[-1]
    if not _PEER_ID_RE.match(peer_id):
        record["reason"] = "invalid_peer_id"
        return record
    host = None
    for i, part in enumerate(parts[:-2]):
        if part in ("ip4", "ip6", "dns4", "dns6", "dns") and i + 1 < len(parts):
            host = parts[i + 1]
            break
    if host is None:
        record["reason"] = "no_host_component"
        return record
    if "tcp" not in parts and "udp" not in parts:
        record["reason"] = "no_transport_component"
        return record
    record.update(valid=True, peer_id=peer_id, host_class=classify_host(host),
                  reason=None)
    return record


def resolve_bootstrap(cli_entries: list[str], env: dict | None = None,
                      seed_file: Path | None = None) -> dict:
    """Merge --bootstrap, OSIRIS_BOOTSTRAP_PEERS and the seed file."""
    env = os.environ if env is None else env
    seed_file = SEED_FILE if seed_file is None else seed_file
    sources: list[tuple[str, str]] = [("cli", e) for e in cli_entries]
    for entry in (env.get("OSIRIS_BOOTSTRAP_PEERS") or "").split(","):
        if entry.strip():
            sources.append(("env", entry))
    seed_present = seed_file.is_file()
    if seed_present:
        for line in seed_file.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.strip().startswith("#"):
                sources.append(("seed_file", line))
    valid: dict[str, dict] = {}
    rejected: list[dict] = []
    for source, entry in sources:
        record = parse_bootstrap_entry(entry)
        record["source"] = source
        if record["valid"]:
            valid.setdefault(record["address"], record)
        elif record["reason"] != "empty_or_comment":
            rejected.append(record)
    peers = sorted(valid.values(), key=lambda r: r["address"])
    classes = sorted({p["host_class"] for p in peers})
    return {
        "peers": peers,
        "rejected": rejected,
        "seed_file": str(seed_file),
        "seed_file_present": seed_present,
        "bootstrap_peers_configured": len(peers),
        "public_bootstrap_available": any(
            p["host_class"] in ("public", "hostname") for p in peers),
        "host_classes": classes,
        # With no reachable bootstrap the node still starts and discovers
        # via mDNS/peer-cache; it just cannot join a wider network yet.
        "join_mode": ("bootstrap" if peers else
                      "mdns_and_peer_cache_only_no_bootstrap_configured"),
    }


def node_env(state_dir: Path, *, listen_port: int, health_port: int,
             bootstrap: list[str], mdns: bool,
             base_env: dict | None = None) -> dict:
    env = dict(os.environ if base_env is None else base_env)
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        state_dir.chmod(0o700)
    except OSError:
        pass
    env.update({
        "OSIRIS_LISTEN_ADDR": f"/ip4/0.0.0.0/tcp/{listen_port}",
        "OSIRIS_HEALTH_HTTP_ADDR": f"127.0.0.1:{health_port}",
        "OSIRIS_NODE_KEY": str(state_dir / "node.key"),
        "OSIRIS_TRANSPORT_KEY": str(state_dir / "transport.key"),
        "OSIRIS_PEER_KEY_STORE": str(state_dir / "peer-keys.sqlite3"),
        "OSIRIS_REVOCATION_REGISTRY": str(state_dir / "revocations.json"),
        "OSIRIS_REPLAY_CACHE": str(state_dir / "replay.json"),
        "OSIRIS_PEER_CACHE": str(state_dir / "peer-cache.json"),
        "OSIRIS_MDNS_ENABLED": "1" if mdns else "0",
        "OSIRIS_BOOTSTRAP_PEERS": ",".join(bootstrap),
        "OSIRIS_PAPER_KILL_SWITCH": env.get("OSIRIS_PAPER_KILL_SWITCH", "engaged"),
    })
    return env


def find_binary(explicit: str = "", env: dict | None = None) -> Path | None:
    env = os.environ if env is None else env
    candidates = [explicit, env.get("OSIRIS_P2P_BINARY", "")]
    for cand in candidates:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return Path(cand)
    for profile in ("release", "debug"):
        cand = ROOT / "services" / "p2p-node" / "target" / profile / "osiris-p2p-node"
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def build_binary() -> Path | None:
    result = subprocess.run(
        ["cargo", "build", "--locked", "--manifest-path",
         str(ROOT / "services" / "p2p-node" / "Cargo.toml"),
         "--bin", "osiris-p2p-node"],
        cwd=ROOT, capture_output=True, text=True, timeout=1800)
    if result.returncode != 0:
        print(result.stderr[-4000:], file=sys.stderr)
        return None
    return find_binary()


def parse_node_log(text: str) -> dict:
    own = _LOG_PEER_ID_RE.search(text)
    connected = sorted({p for p in _LOG_CONNECTED_RE.findall(text)
                        if not own or p != own.group(1)})
    listener = _LOG_LISTENER_RE.search(text)
    return {
        "peer_id": own.group(1) if own else None,
        "listener_address": listener.group(1) if listener else None,
        "connected_peers": connected,
        "connected_peer_count": len(connected),
    }


def write_status(state_dir: Path, status: dict) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "network-status.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, indent=2, sort_keys=True) + "\n",
                   encoding="utf-8")
    tmp.replace(path)
    return path


def keyless_summary() -> dict:
    """Own-node keyless archive summary; honest when unavailable."""
    try:
        sys.path.insert(0, str(ROOT / "services" / "quant-api" / "src"))
        from osiris_api.keyless_pipeline import archive_summary
        summary = archive_summary()
        return {"available": True, "broadcast_scope": "own_node_only",
                "summary": summary, **honesty()}
    except Exception as exc:  # never fabricate a summary
        return {"available": False, "broadcast_scope": "own_node_only",
                "error": type(exc).__name__, **honesty()}


class Supervisor:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.state_dir = Path(args.state_dir).expanduser()
        self.children: dict[str, subprocess.Popen] = {}
        self.stop_event = threading.Event()
        self.keyless_last: dict | None = None
        self.dashboard_state = "not_requested"
        self.evidence_state = "not_requested"

    def _spawn(self, name: str, cmd: list[str], env: dict,
               log_name: str) -> subprocess.Popen:
        log_path = self.state_dir / log_name
        handle = open(log_path, "ab", buffering=0)
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=handle,
                                stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL)
        self.children[name] = proc
        return proc

    def _keyless_loop(self) -> None:
        while not self.stop_event.is_set():
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "run_keyless_pipeline.py"),
                 "ingest", "--hours", str(self.args.keyless_hours)],
                cwd=ROOT, capture_output=True, text=True, timeout=300)
            try:
                payload = json.loads(result.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                payload = {"passed": False, "error": "unparseable_ingest_output"}
            self.keyless_last = {"at": _now(), "exit_code": result.returncode,
                                 "result": payload, **honesty()}
            self.stop_event.wait(self.args.keyless_interval)

    def status(self, bootstrap: dict) -> dict:
        log_path = self.state_dir / "node.log"
        node = parse_node_log(log_path.read_text(
            encoding="utf-8", errors="replace") if log_path.is_file() else "")
        proc = self.children.get("node")
        return {
            "schema": SCHEMA, "generated_at": _now(), "mode": "start",
            "node_running": bool(proc and proc.poll() is None),
            "node_pid": proc.pid if proc else None,
            **node,
            "bootstrap": bootstrap,
            "discovery": {"mdns_enabled": not self.args.no_mdns,
                          "peer_cache_rejoin": True,
                          "dht_bootstrap": bootstrap["bootstrap_peers_configured"] > 0},
            "keyless": ({"enabled": True, "broadcast_scope": "own_node_only",
                         "last_ingest": self.keyless_last,
                         "archive": keyless_summary(), **honesty()}
                        if self.args.keyless else
                        {"enabled": False, **honesty()}),
            "dashboard": {"state": self.dashboard_state,
                          "url": (f"http://127.0.0.1:{self.args.dashboard_port}"
                                  if self.dashboard_state == "running" else None)},
            "auto_evidence_hook": {
                "state": self.evidence_state,
                "note": ("first real second-host join auto-builds the "
                         "evidence bundle + issue-comment draft; never "
                         "auto-posted, acceptance stays false")},
            "health_url": f"http://127.0.0.1:{self.args.health_port}/health",
            **honesty(),
        }

    def run(self) -> int:
        args = self.args
        bootstrap = resolve_bootstrap(args.bootstrap)
        binary = find_binary(args.binary)
        if binary is None and args.build:
            binary = build_binary()
        if binary is None:
            print(json.dumps({
                "schema": SCHEMA, "status": "binary_missing_fail_closed",
                "build_command": ("cargo build --locked --manifest-path "
                                  "services/p2p-node/Cargo.toml "
                                  "--bin osiris-p2p-node"),
                "hint": "re-run with --build, or set OSIRIS_P2P_BINARY",
                "bootstrap": bootstrap, **honesty()}, indent=2, sort_keys=True))
            return 2
        self.state_dir.mkdir(parents=True, exist_ok=True)
        env = node_env(self.state_dir, listen_port=args.listen_port,
                       health_port=args.health_port,
                       bootstrap=[p["address"] for p in bootstrap["peers"]],
                       mdns=not args.no_mdns)
        self._spawn("node", [str(binary)], env, "node.log")

        if args.evidence:
            first = bootstrap["peers"][0]["address"] if bootstrap["peers"] else ""
            self._spawn("evidence", [
                sys.executable, str(SCRIPTS / "host_auto_evidence.py"), "watch",
                "--log", str(self.state_dir / "node.log"),
                "--bootstrap-peer", first,
                "--state-dir", str(self.state_dir / "host"),
                "--out-dir", str(self.state_dir / "evidence-auto"),
                "--health-url", f"http://127.0.0.1:{args.health_port}/health",
                "--timeout", str(max(args.seconds, 3600) if args.seconds else 86400),
            ], env, "evidence-hook.log")
            self.evidence_state = "armed_waiting_for_first_real_join"

        if args.dashboard:
            probe = subprocess.run(
                [sys.executable, "-c", "import uvicorn, osiris_api.main"],
                cwd=ROOT / "services" / "quant-api",
                env={**env, "PYTHONPATH": str(ROOT / "services" / "quant-api" / "src")},
                capture_output=True, text=True, timeout=60)
            if probe.returncode == 0:
                self._spawn("dashboard", [
                    sys.executable, "-m", "uvicorn", "osiris_api.main:app",
                    "--host", "127.0.0.1", "--port", str(args.dashboard_port),
                ], {**env, "PYTHONPATH": str(ROOT / "services" / "quant-api" / "src")},
                    "dashboard.log")
                self.dashboard_state = "running"
            else:
                self.dashboard_state = "unavailable_uvicorn_or_api_not_importable"

        if args.keyless:
            threading.Thread(target=self._keyless_loop, daemon=True).start()

        def _signal(_signum, _frame):
            self.stop_event.set()
        signal.signal(signal.SIGINT, _signal)
        signal.signal(signal.SIGTERM, _signal)

        deadline = time.monotonic() + args.seconds if args.seconds else None
        exit_code = 0
        while not self.stop_event.is_set():
            write_status(self.state_dir, self.status(bootstrap))
            node = self.children["node"]
            if node.poll() is not None:
                exit_code = node.returncode or 1
                break
            if deadline and time.monotonic() >= deadline:
                break
            self.stop_event.wait(min(args.status_interval, 5))
        self.stop_event.set()
        for proc in self.children.values():
            if proc.poll() is None:
                proc.terminate()
        for proc in self.children.values():
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        final = self.status(bootstrap)
        final["node_running"] = False
        final["exit_code"] = exit_code
        write_status(self.state_dir, final)
        print(json.dumps(final, indent=2, sort_keys=True))
        return exit_code


def local_mesh(args: argparse.Namespace) -> int:
    """Sustained same-host multi-node run; honestly labelled, never acceptance."""
    binary = find_binary(args.binary)
    if binary is None and args.build:
        binary = build_binary()
    if binary is None:
        print(json.dumps({"schema": SCHEMA, "status": "binary_missing_fail_closed",
                          **honesty()}, indent=2, sort_keys=True))
        return 2
    base = Path(args.state_dir).expanduser() / "local-mesh"
    procs: list[subprocess.Popen] = []
    nodes: list[dict] = []
    started = time.monotonic()
    try:
        seed_addr = None
        for index in range(args.nodes):
            state = base / f"node-{index}"
            env = node_env(state, listen_port=args.base_port + index,
                           health_port=args.base_port + 1000 + index,
                           bootstrap=[seed_addr] if seed_addr else [],
                           mdns=False)
            handle = open(state / "node.log", "ab", buffering=0)
            proc = subprocess.Popen([str(binary)], cwd=ROOT, env=env,
                                    stdout=handle, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL)
            procs.append(proc)
            nodes.append({"index": index, "state_dir": str(state),
                          "listen_port": args.base_port + index})
            if index == 0:
                peer_id = _wait_peer_id(state / "node.log", args.join_timeout)
                if not peer_id:
                    raise RuntimeError("seed_node_did_not_report_peer_id")
                seed_addr = f"/ip4/127.0.0.1/tcp/{args.base_port}/p2p/{peer_id}"
                nodes[0]["peer_id"] = peer_id
                nodes[0]["bootstrap_address"] = seed_addr
        # Sustained window: hold the mesh up, sampling connections.
        deadline = started + args.seconds
        while time.monotonic() < deadline:
            if any(p.poll() is not None for p in procs):
                break
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        for node in nodes:
            log = Path(node["state_dir"]) / "node.log"
            node.update(parse_node_log(log.read_text(
                encoding="utf-8", errors="replace") if log.is_file() else ""))
            node["running_at_sample"] = procs[node["index"]].poll() is None
        joined = [n for n in nodes[1:] if n["connected_peer_count"] >= 1]
        passed = (len(joined) == max(0, args.nodes - 1)
                  and all(n["running_at_sample"] for n in nodes))
        result = {
            "schema": SCHEMA, "mode": "local-mesh", "generated_at": _now(),
            "passed": passed, "nodes": nodes,
            "sustained_seconds": round(time.monotonic() - started, 2),
            "joined_nodes": len(joined), "total_nodes": args.nodes,
            "scope": "same_host_local_only",
            "independent_hosts_verified": False,
            "public_nat_verified": False,
            "note": ("local mesh proves the bootstrap code path only; "
                     "independent-host/public-NAT acceptance remains external"),
            **honesty(),
        }
        write_status(base, result)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if passed else 1
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def _wait_peer_id(log_path: Path, timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log_path.is_file():
            match = _LOG_PEER_ID_RE.search(log_path.read_text(
                encoding="utf-8", errors="replace"))
            if match:
                return match.group(1)
        time.sleep(0.2)
    return None


def plan(args: argparse.Namespace) -> int:
    bootstrap = resolve_bootstrap(args.bootstrap)
    binary = find_binary(args.binary)
    print(json.dumps({
        "schema": SCHEMA, "mode": "plan", "generated_at": _now(),
        "binary": str(binary) if binary else None,
        "binary_ready": binary is not None,
        "state_dir": str(Path(args.state_dir).expanduser()),
        "listen_port": args.listen_port, "health_port": args.health_port,
        "discovery": {"mdns_enabled": not args.no_mdns,
                      "peer_cache_rejoin": True},
        "bootstrap": bootstrap,
        "keyless": {"enabled": args.keyless, "broadcast_scope": "own_node_only",
                    **honesty()},
        "dashboard_requested": args.dashboard,
        "auto_evidence_hook_requested": args.evidence,
        "next_step": ("sh scripts/start_network.sh" if binary else
                      "cargo build --locked --manifest-path "
                      "services/p2p-node/Cargo.toml --bin osiris-p2p-node"
                      "  (or start --build)"),
        **honesty(),
    }, indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    for name in ("start", "plan", "local-mesh"):
        p = sub.add_parser(name)
        p.add_argument("--state-dir", default=str(Path.home() / ".osiris-network"))
        p.add_argument("--binary", default="")
        p.add_argument("--build", action="store_true",
                       help="cargo build the node binary if missing")
        p.add_argument("--bootstrap", action="append", default=[],
                       help="bootstrap multiaddr ending /p2p/<peer-id> (repeatable)")
        p.add_argument("--listen-port", type=int, default=4001)
        p.add_argument("--health-port", type=int, default=19090)
        p.add_argument("--no-mdns", action="store_true")
        p.add_argument("--keyless", action="store_true",
                       help="own-node keyless ingest loop (never relayed)")
        p.add_argument("--keyless-interval", type=float, default=900)
        p.add_argument("--keyless-hours", type=float, default=3)
        p.add_argument("--dashboard", action="store_true")
        p.add_argument("--dashboard-port", type=int, default=8000)
        p.add_argument("--evidence", action="store_true", default=True,
                       help="arm the auto-evidence hook (default on)")
        p.add_argument("--no-evidence", dest="evidence", action="store_false")
        p.add_argument("--seconds", type=float, default=0,
                       help="start: stop after N seconds (0 = until signal); "
                            "local-mesh: sustained window")
        p.add_argument("--status-interval", type=float, default=5)
        p.add_argument("--nodes", type=int, default=3, help="local-mesh node count")
        p.add_argument("--base-port", type=int, default=24001)
        p.add_argument("--join-timeout", type=float, default=30)
    args = parser.parse_args(argv)
    if args.mode == "plan":
        return plan(args)
    if args.mode == "local-mesh":
        if args.nodes < 2:
            parser.error("local-mesh needs --nodes >= 2")
        if not args.seconds:
            args.seconds = 30
        return local_mesh(args)
    return Supervisor(args).run()


if __name__ == "__main__":
    sys.exit(main())
