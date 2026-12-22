#!/usr/bin/env python3
"""Host auto-complete: first-run self-registration + second-host evidence collector.

When a node starts for the first time on a host it self-registers (a local
``registration.json``; nothing is sent anywhere). When a *different* peer then
actually joins -- a ``peer_connected=<peer_id>`` line for a peer that is not
this node appears in the node log -- the collector automatically:

1. builds an ``osiris.second-host-evidence.v1`` bundle (the exact schema
   ``scripts/second_host_evidence.sh`` writes) from observed log lines and
   host facts only,
2. validates it with the existing checkers
   (``check_second_host_evidence.validate_set`` and
   ``check_second_host_matrix_evidence.evaluate``),
3. writes a manifest (SHA-256 per file) and an issue-comment *draft* for
   #366/#405. The draft is a local file; it is never posted automatically.

Honesty rules (fail closed, never dressed up):
- ``acceptance`` is always ``false`` and ``live_trading_authorized`` always
  ``false`` (PAPER-ONLY). A consistent bundle is not acceptance: independent
  hosts, runbook rows 3-8 and an independent reviewer are still required.
- Loopback / private-LAN / overlay joins are labelled with the class derived
  by the existing checker; they never become "cross-host" evidence.
- ``--synthetic`` (or ``OSIRIS_EVIDENCE_SYNTHETIC=1``) stamps
  ``synthetic: true`` on registration, bundle, verdict and draft, and the
  matrix checker is then run without crediting any row for real evidence.
- No join observed, a self-connection, or a missing own ``peer_id=`` line
  produces no bundle (exit 3 / 2), never a fabricated pass.
- Only the observed ``peer_id=`` / ``listener_ready`` / ``peer_connected=``
  log lines are copied into the bundle excerpt; lines carrying key material
  markers are dropped, never copied.
- First-join idempotence: a given (own peer_id, joined peer_id, git_head)
  triple generates one bundle; re-runs report ``already_collected`` unless
  ``--force`` is given.

Usage:
  # daemon/hook mode: wait for the first real join, then collect once
  python3 scripts/host_auto_evidence.py watch --log node.log \
      --bootstrap-peer /ip4/<other>/tcp/4001/p2p/<PeerId> \
      --state-dir ~/.osiris-host --out-dir ./evidence-auto [--timeout 3600]

  # one-shot hook (e.g. from a wrapper/systemd ExecStartPost or cron)
  python3 scripts/host_auto_evidence.py collect --log node.log \
      --bootstrap-peer /ip4/<other>/tcp/4001/p2p/<PeerId> [same options]

Exit codes: 0 collected (or already collected), 2 unreadable/invalid input,
3 no qualifying join observed yet.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_second_host_evidence import classify_peer, peer_id_of, validate_set  # noqa: E402
from check_second_host_matrix_evidence import evaluate as matrix_evaluate  # noqa: E402

REGISTRATION_SCHEMA = "osiris.host-registration.v1"
COLLECTOR_SCHEMA = "osiris.host-auto-evidence.v1"
_KEY_MARKERS = ("PRIVATE KEY", "node.key", "transport.key", "seed", "mnemonic")
_PEER_ID_RE = re.compile(r"^peer_id=(\S+)\s*$", re.M)
_LISTENER_RE = re.compile(r"listener_ready\b.*\baddress=(\S+)")
_EVENT_RE = re.compile(r"peer_(connected|disconnected)=(\S+)")
_RELAYED_RE = re.compile(r"peer_connection_path\b.*\brelayed=(true|false)\b")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def host_fingerprint(hostname: str) -> str:
    """Stable, non-reversible host fingerprint (hash only, no raw machine id)."""
    machine_id = ""
    for cand in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            machine_id = Path(cand).read_text(encoding="utf-8").strip()
            break
        except OSError:
            continue
    return _sha256_bytes(f"{hostname}\0{machine_id}".encode())


def self_register(state_dir: Path, *, synthetic: bool, hostname: str | None = None,
                  now: datetime | None = None) -> tuple[dict, bool]:
    """Create registration.json on first run; return (registration, created)."""
    path = state_dir / "registration.json"
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None
        if isinstance(existing, dict) and existing.get("schema") == REGISTRATION_SCHEMA:
            return existing, False
        # Corrupt/foreign file: fail closed rather than silently re-registering
        # under a new identity and splitting the evidence trail.
        raise ValueError(f"existing registration unreadable: {path}")
    hostname = hostname or socket.gethostname() or "unknown"
    registration = {
        "schema": REGISTRATION_SCHEMA,
        "registered_at_utc": _stamp(now or _now()),
        "hostname": hostname,
        "host_fingerprint_sha256": host_fingerprint(hostname),
        "platform": platform.platform(),
        "synthetic": bool(synthetic),
        "paper_only": True,
        "live_trading_authorized": False,
        "acceptance": False,
        "note": ("Local first-run self-registration only; nothing was sent "
                 "anywhere and this is not second-host acceptance."),
    }
    _write_json(path, registration)
    return registration, True


def parse_node_log(text: str) -> dict:
    """Extract only the observed facts the evidence schema needs."""
    peer_match = _PEER_ID_RE.search(text)
    listener_match = _LISTENER_RE.search(text)
    # Event order matters: a peer that connected then disconnected is
    # a join that happened, but it is not currently connected, and
    # repeated connect lines for one peer are one joined peer -- the
    # count must never inflate with reconnect churn (#366 honesty).
    ever: list[str] = []
    current: set[str] = set()
    for kind, peer in _EVENT_RE.findall(text):
        if kind == "connected":
            if peer not in ever:
                ever.append(peer)
            current.add(peer)
        else:
            current.discard(peer)
    relayed_matches = _RELAYED_RE.findall(text)
    excerpt = []
    for line in text.splitlines():
        if any(marker in line for marker in _KEY_MARKERS):
            continue  # never copy key-material lines into evidence
        if (line.startswith("peer_id=") or "listener_ready" in line
                or "peer_connected=" in line or "peer_disconnected=" in line):
            excerpt.append(line.strip())
    return {
        "peer_id": peer_match.group(1) if peer_match else "",
        "listener_address": listener_match.group(1) if listener_match else "",
        "connected_peer_ids": ever,
        "currently_connected_peer_ids": sorted(current),
        "connection_relayed": relayed_matches[-1] if relayed_matches else "not-observed",
        # Latest lines, so a disconnect after many connects is visible.
        "log_excerpt": excerpt[-50:],
    }


def _git_head(cwd: Path) -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd,
                             capture_output=True, text=True, timeout=10)
        head = out.stdout.strip()
        return head if re.fullmatch(r"[0-9a-f]{40}", head) else "not-a-git-checkout"
    except (OSError, subprocess.TimeoutExpired):
        return "not-a-git-checkout"


def _binary_sha256(binary: str) -> str:
    if not binary:
        return "unavailable"
    try:
        return _sha256_bytes(Path(binary).read_bytes())
    except OSError:
        return "unavailable"


def build_bundle(*, registration: dict, facts: dict, bootstrap_peer: str,
                 git_head: str, binary_sha256: str, health_ok: int,
                 synthetic: bool, now: datetime | None = None) -> dict:
    """Evidence bundle in the existing v1 schema, from observed facts only."""
    joined = [p for p in facts["connected_peer_ids"] if p != facts["peer_id"]]
    bundle = {
        "schema": "osiris.second-host-evidence.v1",
        "captured_at_utc": _stamp(now or _now()),
        "classification": classify_peer(bootstrap_peer),
        "result": "peer-connected" if joined else "peer-not-connected",
        "live_trading_authorized": False,
        "paper_only": True,
        "synthetic": bool(synthetic),
        "acceptance": False,
        "host": {"hostname": registration["hostname"],
                 "uname": platform.platform(),
                 "tailscale_ipv4": "",
                 "host_fingerprint_sha256": registration["host_fingerprint_sha256"]},
        "git_head": git_head,
        "binary_sha256": binary_sha256,
        "peer_id": facts["peer_id"],
        "listener_address": facts["listener_address"],
        "bootstrap_peer": bootstrap_peer,
        "peer_connected_count": len(joined),
        "joined_peer_ids": sorted(set(joined)),
        "connection_relayed": facts["connection_relayed"],
        "health_ok": 1 if health_ok else 0,
        "dr": None,
        "collector": {
            "schema": COLLECTOR_SCHEMA,
            "mode": "auto-first-join",
            "registered_at_utc": registration["registered_at_utc"],
            "currently_connected_peer_ids":
                facts.get("currently_connected_peer_ids", []),
            "log_excerpt": facts["log_excerpt"],
        },
        "limitations": [
            "auto-collected on first observed join; single run, not a soak, not independent review",
            "loopback/private-lan classes prove local wiring only; overlay-candidate proves overlay reachability, not public NAT traversal or relay/DCUtR acceptance",
            "acceptance=false: runbook rows 3-8 and an independent reviewer are still required (#366/#405)",
        ] + (["SYNTHETIC fixture: not real second-host evidence, credits nothing"]
             if synthetic else []),
    }
    return bundle


def render_issue_comment_draft(bundle: dict, verdict: dict, matrix: dict) -> str:
    """Local draft only -- this tool never posts it."""
    synthetic_banner = ("\n> **SYNTHETIC** -- test fixture, not real second-host "
                        "evidence; credits nothing.\n" if bundle["synthetic"] else "")
    return f"""<!-- DRAFT ONLY: generated locally by scripts/host_auto_evidence.py.
     Review before posting; this file was NOT posted automatically. -->
## Second-host evidence bundle (auto-collected, acceptance=false)
{synthetic_banner}
- Captured (UTC): `{bundle['captured_at_utc']}`
- Host: `{bundle['host']['hostname']}` (fingerprint `{bundle['host']['host_fingerprint_sha256'][:16]}...`)
- Own peer_id: `{bundle['peer_id']}`
- Joined peer_id(s): {', '.join('`' + p + '`' for p in bundle['joined_peer_ids']) or 'none observed'}
- Bootstrap peer: `{bundle['bootstrap_peer'] or 'none'}`
- Classification (derived by checker, not self-asserted): `{verdict['derived_classifications'][0] if verdict['derived_classifications'] else 'unknown'}`
- Result: `{bundle['result']}`; peer_connected_count: {bundle['peer_connected_count']}
- Git head: `{bundle['git_head']}`; binary SHA-256: `{bundle['binary_sha256']}`
- Bundle consistent (existing checker): **{str(verdict['consistent']).lower()}**; errors: {verdict['errors'] or 'none'}
- Matrix rows credited: {matrix['credited_rows'] or 'none'} (scope only, see runbook)
- **acceptance: false** -- this bundle alone does not satisfy #366/#405.
  Independent hosts, runbook rows 3-8 (NAT/relay, DCUtR, mesh, soak, outage,
  revocation) and an independent reviewer are still required.
- PAPER-ONLY: `live_trading_authorized=false`.

Attach `evidence.json` + `manifest.json` from the bundle directory after
reviewing them for anything you do not want to share. Never share node keys.
"""


def _probe_health(url: str) -> int:
    if not url:
        return 0
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310 - local health only
            return 1 if resp.status == 200 else 0
    except Exception:
        return 0


def collect(*, log_path: Path, bootstrap_peer: str, state_dir: Path, out_dir: Path,
            binary: str = "", git_head: str = "", health_ok: int = 0,
            health_url: str = "",
            synthetic: bool = False, force: bool = False,
            hostname: str | None = None, now: datetime | None = None) -> dict:
    """One-shot collection. Returns a result dict; raises ValueError on bad input.

    ``status`` is ``collected``, ``already_collected`` or ``no_join_observed``.
    """
    registration, created = self_register(state_dir, synthetic=synthetic,
                                          hostname=hostname, now=now)
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ValueError(f"node log unreadable: {log_path}: {exc}") from exc
    facts = parse_node_log(text)
    if not facts["peer_id"]:
        raise ValueError("node log has no peer_id= line; refusing to fabricate identity")
    joined = sorted({p for p in facts["connected_peer_ids"] if p != facts["peer_id"]})
    if not joined:
        return {"status": "no_join_observed", "registered": created,
                "acceptance": False, "live_trading_authorized": False,
                "synthetic": bool(synthetic)}
    # If a bootstrap peer was named, the observed join must be that peer;
    # an unrelated connection must not be dressed up as the second host.
    expected = peer_id_of(bootstrap_peer)
    if expected and expected not in joined:
        return {"status": "no_join_observed", "registered": created,
                "reason": "bootstrap_peer_not_among_joined_peers",
                "acceptance": False, "live_trading_authorized": False,
                "synthetic": bool(synthetic)}

    head = git_head or _git_head(Path.cwd())
    dedupe_key = _sha256_bytes(
        f"{facts['peer_id']}\0{','.join(joined)}\0{head}".encode())[:16]
    state_path = state_dir / "collector-state.json"
    state = {"schema": COLLECTOR_SCHEMA, "collected": {}}
    if state_path.exists():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("collected"), dict):
                state = loaded
        except (OSError, json.JSONDecodeError):
            pass  # state is a dedupe cache only; bundle files are the record
    if dedupe_key in state["collected"] and not force:
        return {"status": "already_collected", "registered": created,
                "bundle_dir": state["collected"][dedupe_key],
                "acceptance": False, "live_trading_authorized": False,
                "synthetic": bool(synthetic)}

    bundle = build_bundle(registration=registration, facts=facts,
                          bootstrap_peer=bootstrap_peer, git_head=head,
                          binary_sha256=_binary_sha256(binary),
                          health_ok=health_ok or _probe_health(health_url),
                          synthetic=synthetic, now=now)
    # Validate with the existing checkers; never override their verdict.
    verdict = validate_set([bundle])
    matrix = matrix_evaluate(bundle, allow_synthetic=False)
    combined = {
        "schema": COLLECTOR_SCHEMA,
        "synthetic": bool(synthetic),
        "acceptance": False,
        "close_ready_366_405": False,
        "live_trading_authorized": False,
        "paper_only": True,
        "second_host_evidence_verdict": verdict,
        "matrix_verdict": matrix,
        "note": ("Consistency/scope only. Acceptance still requires genuinely "
                 "independent hosts, runbook rows 3-8 and independent review."),
    }
    bundle_dir = out_dir / f"evidence-auto-{bundle['captured_at_utc']}-{dedupe_key}"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    _write_json(bundle_dir / "evidence.json", bundle)
    _write_json(bundle_dir / "registration.json", registration)
    _write_json(bundle_dir / "verdict.json", combined)
    (bundle_dir / "issue-comment-draft.md").write_text(
        render_issue_comment_draft(bundle, verdict, matrix), encoding="utf-8")
    manifest = {
        "schema": "osiris.evidence-manifest.v1",
        "synthetic": bool(synthetic),
        "acceptance": False,
        "live_trading_authorized": False,
        "files": {name: _sha256_bytes((bundle_dir / name).read_bytes())
                  for name in ("evidence.json", "registration.json",
                               "verdict.json", "issue-comment-draft.md")},
    }
    _write_json(bundle_dir / "manifest.json", manifest)
    state["collected"][dedupe_key] = str(bundle_dir)
    _write_json(state_path, state)
    return {"status": "collected", "registered": created,
            "bundle_dir": str(bundle_dir),
            "classification": bundle["classification"],
            "consistent": verdict["consistent"], "errors": verdict["errors"],
            "matrix_credited_rows": matrix["credited_rows"],
            "acceptance": False, "live_trading_authorized": False,
            "synthetic": bool(synthetic)}


def watch(*, timeout: float, interval: float, **kwargs) -> dict:
    """Daemon hook: poll the log until the first qualifying join, then collect."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = collect(**kwargs)
        except ValueError as exc:
            # Log may exist before the node prints peer_id=; keep waiting
            # until the deadline, then surface the error honestly.
            if time.monotonic() >= deadline:
                raise
            result = {"status": "no_join_observed", "reason": str(exc)}
        if result["status"] != "no_join_observed":
            return result
        if time.monotonic() >= deadline:
            return result
        time.sleep(max(0.05, interval))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    for name in ("collect", "watch"):
        p = sub.add_parser(name)
        p.add_argument("--log", required=True, help="node log file to observe")
        p.add_argument("--bootstrap-peer", default="",
                       help="expected second-host multiaddr (.../p2p/<PeerId>)")
        p.add_argument("--state-dir", default=str(Path.home() / ".osiris-host"))
        p.add_argument("--out-dir", default="evidence-auto")
        p.add_argument("--binary", default=os.environ.get("OSIRIS_P2P_BINARY", ""))
        p.add_argument("--git-head", default="")
        p.add_argument("--health-ok", action="store_true",
                       help="caller observed /health OK for this node")
        p.add_argument("--health-url",
                       default=os.environ.get(
                           "OSIRIS_HEALTH_URL", "http://127.0.0.1:19090/health"),
                       help="local node /health URL to probe at collect time "
                            "(empty string disables; a failed probe is "
                            "recorded as health_ok=0, never assumed)")
        p.add_argument("--synthetic", action="store_true",
                       default=os.environ.get("OSIRIS_EVIDENCE_SYNTHETIC") == "1",
                       help="label everything SYNTHETIC (test fixtures only)")
        p.add_argument("--force", action="store_true",
                       help="collect again even if this join was already collected")
        if name == "watch":
            p.add_argument("--timeout", type=float, default=3600.0)
            p.add_argument("--interval", type=float, default=5.0)
    args = parser.parse_args(argv)
    kwargs = dict(log_path=Path(args.log), bootstrap_peer=args.bootstrap_peer,
                  state_dir=Path(args.state_dir), out_dir=Path(args.out_dir),
                  binary=args.binary, git_head=args.git_head,
                  health_ok=1 if args.health_ok else 0,
                  health_url=args.health_url,
                  synthetic=args.synthetic, force=args.force)
    try:
        result = (watch(timeout=args.timeout, interval=args.interval, **kwargs)
                  if args.mode == "watch" else collect(**kwargs))
    except ValueError as exc:
        print(json.dumps({"status": "error", "error": str(exc),
                          "acceptance": False, "live_trading_authorized": False}))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] in ("collected", "already_collected") else 3


if __name__ == "__main__":
    sys.exit(main())
