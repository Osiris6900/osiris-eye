#!/usr/bin/env python3
"""Bounded, same-run artifact coordination for independent P2P CI hosts.

Only endpoint addresses, SSH *public* host keys, and completion status belong in
these artifacts. SSH client private keys and node key/state directories do not.
"""
from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import time
import tempfile


def artifact_exists(repository: str, run_id: str, name: str, *, timeout: float = 30) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("invalid repository")
    if not run_id.isdecimal():
        raise ValueError("invalid run ID")
    if not 0 < timeout <= 30:
        raise ValueError("artifact API timeout must be between 0 and 30 seconds")
    response = subprocess.run(
        ["gh", "api", f"repos/{repository}/actions/runs/{run_id}/artifacts?per_page=100"],
        check=True, capture_output=True, text=True, timeout=timeout,
    )
    return any(
        artifact.get("name") == name and artifact.get("expired") is False
        for artifact in json.loads(response.stdout)["artifacts"]
    )


def wait_for_artifact(repository: str, run_id: str, name: str, timeout: float) -> None:
    if not 0 < timeout <= 2700:
        raise ValueError("artifact timeout must be between 0 and 2700 seconds")
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for same-run artifact: {name}")
        try:
            found = artifact_exists(repository, run_id, name, timeout=min(30, remaining))
            # A response arriving after the deadline cannot release another host.
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for same-run artifact: {name}")
            if found:
                print(f"Same-run artifact ready: {name}", flush=True)
                return
        except (subprocess.SubprocessError, KeyError, json.JSONDecodeError):
            # Temporary API errors do not skip the gate or print auth-bearing output.
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for same-run artifact: {name}")
        time.sleep(min(3, remaining))



COORDINATED_ARTIFACTS = {
    "p2p-endpoint.json": "p2p-endpoint",
    "p2p-host-b-ready.json": "p2p-host-b-ready",
    "p2p-host-a-result.json": "p2p-host-a-finished",
    "host-a.pub": "capacity-a-pub",
    "host-b.json": "capacity-b-endpoint",
    "host-c.json": "capacity-c-endpoint",
    "result.json": "capacity-controller-finished",
}


def _valid_coordinated_json(filename: str, path: Path) -> bool:
    """Check actual downloaded coordination bytes, including SSH public keys."""
    if not path.is_file() or path.is_symlink() or not 0 < path.stat().st_size <= 8192:
        return False
    try:
        raw = path.read_text(encoding="utf-8")
        if filename == "host-a.pub":
            public_host_key(raw)
            return True
        payload = json.loads(raw)
    except (OSError, ValueError, UnicodeError):
        return False
    if not isinstance(payload, dict):
        return False
    if filename == "p2p-endpoint.json":
        try:
            address = ipaddress.ip_address(payload["tailscale_ip"])
        except (KeyError, ValueError, TypeError):
            return False
        peer = payload.get("peer_id")
        return (
            address.version == 4
            and address in ipaddress.ip_network("100.64.0.0/10")
            and type(payload.get("port")) is int
            and payload["port"] == 4001
            and isinstance(peer, str)
            and re.fullmatch(r"[A-Za-z0-9]{10,128}", peer) is not None
        )
    if filename in ("host-b.json", "host-c.json"):
        try:
            address = ipaddress.ip_address(payload["ip"])
            public_host_key(payload["ssh_host_key"])
        except (KeyError, ValueError, TypeError, AttributeError):
            return False
        return (
            address.version == 4
            and address in ipaddress.ip_network("100.64.0.0/10")
            and type(payload.get("ssh_port")) is int
            and payload["ssh_port"] == 22
        )
    if filename == "p2p-host-b-ready.json":
        # Readiness releases Host A to wait for observations; only an
        # explicit success may do that, never a failure/cancelled status.
        return payload.get("status") == "success"
    if filename in ("p2p-host-a-result.json", "result.json"):
        return payload.get("status") in ("success", "failure", "cancelled", "skipped")
    return False


def download_same_run_artifact(
    repository: str, run_id: str, run_attempt: str, name: str,
    destination: Path, *, timeout: float = 600,
) -> None:
    """Retry until artifact ZIP bytes are downloadable and payload is valid.

    The GitHub artifacts listing may expose a name while its backing blob
    still returns 404/BlobNotFound. A listing is not a download guarantee.
    Do not print the command stderr (which can contain provider details).
    """
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("invalid repository")
    if not run_id.isdecimal() or not run_attempt.isdecimal():
        raise ValueError("invalid run identity")
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", name)
        or not name.endswith(f"-{run_id}-{run_attempt}")
    ):
        raise ValueError("artifact does not belong to requested run attempt")
    destination = Path(destination)
    if destination.name not in COORDINATED_ARTIFACTS:
        raise ValueError("unexpected artifact destination")
    prefix = COORDINATED_ARTIFACTS[destination.name]
    if prefix is not None and name != f"{prefix}-{run_id}-{run_attempt}":
        raise ValueError("artifact does not match coordination destination")
    if not 0 < timeout <= 2700:
        raise ValueError("artifact download timeout must be between 0 and 2700 seconds")
    destination.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    attempts = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Same-run artifact not downloadable/valid after {attempts} attempts: {name}"
            )
        attempts += 1
        with tempfile.TemporaryDirectory(prefix="osiris-artifact-", dir=destination.parent) as temp:
            staged = Path(temp) / destination.name
            try:
                result = subprocess.run(
                    [
                        "gh", "run", "download", run_id,
                        "--repo", repository,
                        "--name", name,
                        "--dir", temp,
                    ],
                    check=False, capture_output=True, text=True,
                    timeout=min(30, remaining),
                )
                valid = (
                    result.returncode == 0
                    and time.monotonic() < deadline
                    and _valid_coordinated_json(destination.name, staged)
                )
                if valid:
                    # Only commit an actual validated file; never release a
                    # peer on an artifact-listing lookup or partial download.
                    os.replace(staged, destination)
                    print(
                        f"Same-run artifact bytes downloaded and verified: {name} "
                        f"(attempts={attempts})",
                        flush=True,
                    )
                    return
            except (subprocess.SubprocessError, OSError):
                # Retries include 404/BlobNotFound and intermittent GitHub API
                # or storage errors, but never turn a failure into success.
                pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Same-run artifact not downloadable/valid after {attempts} attempts: {name}"
            )
        if attempts == 1 or attempts % 10 == 0:
            print(f"Artifact ZIP not yet downloadable; retrying ({attempts}): {name}", flush=True)
        time.sleep(min(3, remaining))


def diagnose_tailscale_path(endpoint: Path, timeout: float = 180) -> None:
    """Wait (bounded) for the overlay path to Host A to actually carry traffic.

    Two fresh ephemeral runners can take longer than one 10s
    ``tailscale ping`` to establish a direct/DERP path, so a single-shot
    ping+TCP probe hard-fails runs whose libp2p dial (120s budget) would
    have succeeded. Retry both probes until they pass together or the
    deadline expires; never release Host B on a partial pass.

    The ping must not require a direct path: ``tailscale ping`` defaults
    to ``--until-direct=true`` with 10 pings, so a runner pair whose
    overlay traffic relays via DERP gets 10 successful pongs and then
    exit 1 ("direct connection not established"). That made every
    DERP-only pair fail this gate for the full retry budget (runs
    584/586/587/590 on 2026-12-23, diagnose step exactly 180s, while
    direct-path pairs passed in 3-5s) even though the libp2p TCP dial
    works over DERP. This acceptance is same-owner overlay evidence,
    not direct/NAT-traversal proof, so one pong via any route plus the
    TCP probe is the correct release condition.
    """
    if not 0 < timeout <= 600:
        raise ValueError("diagnose timeout must be between 0 and 600 seconds")
    endpoint = Path(endpoint)
    if not _valid_coordinated_json("p2p-endpoint.json", endpoint):
        raise ValueError("invalid Host A endpoint payload")
    payload = json.loads(endpoint.read_text(encoding="utf-8"))
    address = str(ipaddress.ip_address(payload["tailscale_ip"]))
    port = str(payload["port"])
    deadline = time.monotonic() + timeout
    attempts = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Tailscale path to Host A not ready after {attempts} attempts"
            )
        attempts += 1
        probe_timeout = min(15.0, remaining)
        ping_route = "unknown"
        try:
            ping = subprocess.run(
                ["tailscale", "ping", "--until-direct=false", "-c", "1",
                 "--timeout=5s", address],
                check=False, capture_output=True, text=True,
                timeout=probe_timeout,
            )
            ping_status = ping.returncode
            # Classify the route for the evidence log without echoing the
            # raw pong line: DERP relay is a valid overlay path here.
            if "via DERP" in ping.stdout:
                ping_route = "derp"
            elif "pong from" in ping.stdout:
                ping_route = "direct"
        except (subprocess.SubprocessError, OSError):
            ping_status = -1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Tailscale path to Host A not ready after {attempts} attempts"
            )
        try:
            tcp = subprocess.run(
                ["nc", "-vz", "-w", "5", address, port],
                check=False, capture_output=True, text=True,
                timeout=min(15.0, remaining),
            )
            tcp_status = tcp.returncode
        except (subprocess.SubprocessError, OSError):
            tcp_status = -1
        print(
            f"TAILSCALE_DIAGNOSE_ATTEMPT={attempts} "
            f"TAILSCALE_PING_EXIT={ping_status} TAILSCALE_ROUTE={ping_route} "
            f"TCP_4001_EXIT={tcp_status}",
            flush=True,
        )
        if ping_status == 0 and tcp_status == 0:
            print(
                f"TAILSCALE_PATH_READY attempts={attempts} route={ping_route}",
                flush=True,
            )
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Tailscale path to Host A not ready after {attempts} attempts"
            )
        time.sleep(min(5.0, remaining))


def public_host_key(value: str) -> str:
    fields = value.strip().split()
    if len(fields) not in (2, 3) or fields[0] != "ssh-ed25519":
        raise ValueError("expected one Ed25519 SSH public host key")
    raw = base64.b64decode(fields[1], validate=True)
    # OpenSSH wire encoding: uint32 length + algorithm + uint32 length + 32 bytes.
    if len(raw) != 51 or raw[:19] != b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20":
        raise ValueError("malformed Ed25519 SSH public host key")
    return " ".join(fields[:2])


def write_endpoint(path: Path, ip: str, host_key_path: Path) -> None:
    address = str(ipaddress.ip_address(ip))
    path.write_text(json.dumps({"ip": address, "ssh_port": 22,
                               "ssh_host_key": public_host_key(host_key_path.read_text())}) + "\n")


def write_known_hosts(path: Path, endpoints: list[Path]) -> None:
    lines = []
    for endpoint_path in endpoints:
        endpoint = json.loads(endpoint_path.read_text())
        address = str(ipaddress.ip_address(endpoint["ip"]))
        if endpoint.get("ssh_port") != 22:
            raise ValueError("unsupported SSH endpoint port")
        lines.append(f"{address} {public_host_key(endpoint['ssh_host_key'])}\n")
    if not lines:
        raise ValueError("no SSH host keys to pin")
    path.write_text("".join(lines))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    wait = subparsers.add_parser("wait-artifact")
    wait.add_argument("--name", required=True)
    wait.add_argument("--timeout", type=float, default=600)
    download = subparsers.add_parser("download-artifact")
    download.add_argument("--name", required=True)
    download.add_argument("--destination", type=Path, required=True)
    download.add_argument("--timeout", type=float, default=600)
    endpoint = subparsers.add_parser("write-endpoint")
    endpoint.add_argument("--path", type=Path, required=True)
    endpoint.add_argument("--ip", required=True)
    endpoint.add_argument("--host-key", type=Path, required=True)
    known_hosts = subparsers.add_parser("known-hosts")
    known_hosts.add_argument("--path", type=Path, required=True)
    known_hosts.add_argument("--endpoint", type=Path, action="append", required=True)
    diagnose = subparsers.add_parser("diagnose-tailscale")
    diagnose.add_argument("--endpoint", type=Path, required=True)
    diagnose.add_argument("--timeout", type=float, default=180)
    result = subparsers.add_parser("write-result")
    result.add_argument("--path", type=Path, required=True)
    result.add_argument("--status", choices=("success", "failure", "cancelled", "skipped"), required=True)
    args = parser.parse_args()
    if args.command == "wait-artifact":
        wait_for_artifact(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"],
                          args.name, args.timeout)
    elif args.command == "download-artifact":
        download_same_run_artifact(
            os.environ["GITHUB_REPOSITORY"],
            os.environ["GITHUB_RUN_ID"],
            os.environ["GITHUB_RUN_ATTEMPT"],
            args.name, args.destination, timeout=args.timeout,
        )
    elif args.command == "diagnose-tailscale":
        diagnose_tailscale_path(args.endpoint, timeout=args.timeout)
    elif args.command == "write-endpoint":
        write_endpoint(args.path, args.ip, args.host_key)
    elif args.command == "known-hosts":
        write_known_hosts(args.path, args.endpoint)
    elif args.command == "write-result":
        args.path.parent.mkdir(parents=True, exist_ok=True)
        args.path.write_text(json.dumps({"status": args.status}) + "\n")


if __name__ == "__main__":
    main()
