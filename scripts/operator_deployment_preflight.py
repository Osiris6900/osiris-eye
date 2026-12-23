#!/usr/bin/env python3
"""One-command operator deployment provisioning + preflight (paper-only).

Until now an operator had to stitch three procedures together by hand:
build/pin the 11 Rust verifier bridges
(``scripts/pin_rust_verifiers.py``), generate Ed25519 actor + audit
checkpoint keys in Rust custody format, and pin the resulting public
keys -- with nothing checking the whole set agrees before startup.
This tool is that one command:

- ``provision`` builds (or pins ``--bin-dir``) every Rust bridge,
  generates fresh Ed25519 actor and audit-checkpoint seeds as
  owner-only ``0600`` files (never overwriting an existing key;
  ``--reuse-existing-keys`` re-pins keys already in place), derives
  the public keys *only* through the digest-pinned Rust
  ``key-custody`` binary (Python never reads a seed back), and writes
  a ``0600`` env file plus a public deployment manifest pinning every
  bridge digest and both public-key digests. It then runs the full
  ``verify`` preflight and fails closed if anything disagrees.
- ``verify`` is the fail-closed deployment preflight: env file mode,
  every bridge ``REQUIRED=1`` with matching digest, both key files
  present/non-symlink/exactly ``0600``, manifest pins matching the
  env, and a live Rust sign+verify round-trip for the actor key and
  a sign probe for the audit key whose public keys must equal the
  pins. Any gap exits 1.
- ``template`` prints the placeholder env template (also committed
  as ``config/operator_deployment.env.example``); ``verify`` refuses
  it, by design.

Paper-only: ``live_trading_authorized`` is always ``false``. Private
seeds are never printed, logged, or written anywhere except their
``0600`` key files; reports carry public keys and digests only.
Provisioning authorizes no live trading, no data licence, and no
external acceptance (independent review / second host stay external).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pin_rust_verifiers as pin

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "osiris.operator-deployment.v1"
ROLES = ("observation", "license", "model_approval", "risk_approval")
_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_PLACEHOLDER = "REPLACE_WITH_"
_PROBE_SUBJECT = "operator-deployment-preflight"
_PROBE_ARTIFACT = hashlib.sha256(
    b"osiris.operator-deployment-preflight.v1").hexdigest()
_ZERO_HASH = "0" * 64


class DeployError(ValueError):
    """Provisioning/preflight input is invalid; do not start."""


def _check_id(value: str, what: str) -> str:
    if not _ID_RE.match(value or ""):
        raise DeployError(f"{what}_invalid:{value!r}")
    return value


def _public_key_digest(public_key_hex: str) -> str:
    return hashlib.sha256(bytes.fromhex(public_key_hex)).hexdigest()


def _ensure_private_dir(path: Path) -> None:
    if path.is_symlink():
        raise DeployError(f"state_dir_symlink_refused:{path}")
    path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise DeployError(f"state_dir_not_directory:{path}")
    os.chmod(path, 0o700)


def _generate_key_file(path: Path) -> None:
    """Create a fresh 32-byte Ed25519 seed file, O_EXCL, mode 0600."""
    seed = bytearray(secrets.token_bytes(32))
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, bytes(seed))
            os.fsync(fd)
        finally:
            os.close(fd)
    except FileExistsError as exc:
        raise DeployError(f"key_file_exists_refusing_overwrite:{path}") from exc
    finally:
        for i in range(len(seed)):
            seed[i] = 0
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        path.unlink(missing_ok=True)
        raise DeployError(f"key_file_mode_not_0600:{path}")


def _key_file_problem(path: Path) -> str | None:
    """Stat-only key check; the seed bytes are never read here."""
    if path.is_symlink():
        return "key_file_symlink_refused"
    try:
        info = path.stat()
    except OSError:
        return "key_file_missing"
    if not stat.S_ISREG(info.st_mode):
        return "key_file_not_regular"
    if stat.S_IMODE(info.st_mode) != 0o600:
        return "key_file_mode_not_0600"
    return None


def _seed_file_problem(path: Path) -> str | None:
    problem = _key_file_problem(path)
    if problem:
        return problem
    # 32 raw seed bytes, or 64 hex chars with optional newline -- the
    # two shapes the Rust custody parser accepts.
    if path.stat().st_size not in (32, 64, 65):
        return "key_file_size_invalid"
    return None


def _custody_run(env: dict[str, str], payload: str,
                 extra_env: dict[str, str]) -> dict:
    """Invoke the digest-pinned key-custody binary; raise on any gap."""
    binary = Path(env.get("OSIRIS_RUST_KEY_CUSTODY_BIN", ""))
    expected = env.get("OSIRIS_RUST_KEY_CUSTODY_SHA256", "").strip().lower()
    if (binary.is_symlink() or not binary.is_file()
            or not _HEX64_RE.match(expected)
            or pin.sha256_file(binary) != expected):
        raise DeployError("key_custody_binary_not_digest_pinned")
    try:
        result = subprocess.run(
            [str(binary)], input=payload.encode("utf-8"),
            capture_output=True, timeout=10, check=False,
            env=dict(extra_env))
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeployError("key_custody_unavailable") from exc
    if result.returncode != 0 or len(result.stdout) > 4096:
        raise DeployError(
            f"key_custody_rejected:rc={result.returncode}")
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError) as exc:
        raise DeployError("key_custody_verdict_malformed") from exc
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != "osiris.key-custody.v1"
            or verdict.get("live_trading_authorized") is not False
            or verdict.get("verified") is not True
            or verdict.get("reasons") != []):
        raise DeployError("key_custody_verdict_disagrees")
    return verdict


def _actor_probe(env: dict[str, str], *, actor: str, roles: list[str],
                 key_file: Path) -> str:
    """Sign + verify round-trip in Rust; return the public key hex."""
    now_us = int(time.time() * 1_000_000)
    nonce = secrets.token_hex(16)
    role = roles[0]
    verdict = _custody_run(env, "\t".join([
        "osiris.key-custody.v1", "ed25519-sign", role, actor,
        _PROBE_SUBJECT, _PROBE_ARTIFACT, str(now_us),
        str(now_us + 60_000_000), nonce]) + "\n",
        {"OSIRIS_ACTOR_KEY_FILE": str(key_file)})
    public_key = verdict.get("public_key_hex", "")
    signature = verdict.get("signature_hex", "")
    if not _HEX64_RE.match(str(public_key)) or not re.match(
            r"^[0-9a-f]{128}$", str(signature)):
        raise DeployError("actor_probe_verdict_malformed")
    # Verifier must differ from signer (enforced in Rust too).
    _custody_run(env, "\n".join([
        "\t".join(["osiris.key-custody.v1", "ed25519-verify",
                   str(now_us + 1_000_000), f"{actor}-verifier",
                   role, _PROBE_SUBJECT]),
        "\t".join(["actor", actor, public_key, "0", ",".join(roles)]),
        "\t".join(["attestation", role, actor, _PROBE_SUBJECT,
                   _PROBE_ARTIFACT, str(now_us),
                   str(now_us + 60_000_000), nonce, signature]),
    ]) + "\n", {})
    return public_key


def _audit_probe(env: dict[str, str], *, signer_id: str,
                 key_file: Path) -> str:
    now_us = int(time.time() * 1_000_000)
    verdict = _custody_run(env, "\t".join([
        "osiris.key-custody.v1", "audit-checkpoint-sign", signer_id,
        # sequence 0, event_count 1 (Rust requires event_count = seq + 1)
        _PROBE_SUBJECT, "0", "1", _PROBE_ARTIFACT, _ZERO_HASH,
        str(now_us)]) + "\n",
        {"OSIRIS_AUDIT_CHECKPOINT_KEY_FILE": str(key_file)})
    public_key = verdict.get("public_key_hex", "")
    if not _HEX64_RE.match(str(public_key)):
        raise DeployError("audit_probe_verdict_malformed")
    return public_key


def render_template(registry: dict) -> str:
    lines = [
        "# Operator deployment env template (paper-only,",
        "# live_trading_authorized=false). Do NOT deploy placeholders:",
        "#   python3 scripts/operator_deployment_preflight.py provision \\",
        "#       --state-dir /var/lib/osiris",
        "# generates 0600 Ed25519 actor/audit keys, pins every Rust",
        "# bridge digest + both public keys, and verifies fail-closed",
        "# (docs/OPERATOR_DEPLOYMENT_PREFLIGHT.md). `verify` refuses",
        "# this template, by design.",
        "",
    ]
    for bridge in registry["bridges"]:
        lines.append(f"# {bridge['name']}: {bridge['binary']}")
        lines.append(f"{bridge['bin_env']}=/opt/osiris/bin/{bridge['binary']}")
        lines.append(f"{bridge['sha256_env']}={_PLACEHOLDER}PINNED_SHA256")
        lines.append(f"{bridge['required_env']}=1")
        for extra in bridge.get("extra_env", []):
            lines.append(f"{extra}={_PLACEHOLDER}OPERATOR_PATH")
        lines.append("")
    lines += [
        "# Ed25519 actor key (0600 seed file, Rust custody only) + pin:",
        "OSIRIS_ACTOR_KEY_FILE=" + _PLACEHOLDER + "OPERATOR_PATH",
        "OSIRIS_ACTOR_PUBLIC_KEY_HEX=" + _PLACEHOLDER + "PINNED_PUBLIC_KEY_HEX",
        "OSIRIS_ACTOR_REGISTRY_FILE=" + _PLACEHOLDER + "OPERATOR_PATH",
        "",
        "# Ed25519 audit checkpoint key (0600) + verifier pin:",
        "OSIRIS_AUDIT_CHECKPOINT_KEY_FILE=" + _PLACEHOLDER + "OPERATOR_PATH",
        "OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID=" + _PLACEHOLDER + "SIGNER_ID",
        "OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX="
        + _PLACEHOLDER + "PINNED_PUBLIC_KEY_HEX",
        "OSIRIS_AUDIT_ACTOR=" + _PLACEHOLDER + "ACTOR_ID",
        "OSIRIS_AUDIT_ANCHOR_PATH=" + _PLACEHOLDER + "OPERATOR_PATH",
        "OSIRIS_OPERATOR_DEPLOYMENT_MANIFEST="
        + _PLACEHOLDER + "OPERATOR_PATH",
    ]
    return "\n".join(lines) + "\n"


def _write_atomic(path: Path, text: str, mode: int) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                               prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def provision(*, state_dir: Path, bin_dir: Path | None, build: bool,
              actor: str, roles: list[str], audit_signer_id: str,
              paper_broker_credential_file: str = "",
              paper_broker_state_dir: str = "",
              reuse_existing_keys: bool = False,
              force: bool = False,
              registry: dict | None = None) -> dict:
    registry = registry if registry is not None else pin.load_registry()
    _check_id(actor, "actor")
    _check_id(audit_signer_id, "audit_signer_id")
    if not roles or any(r not in ROLES for r in roles) \
            or len(set(roles)) != len(roles):
        raise DeployError(f"roles_invalid:{roles}")
    state_dir = Path(state_dir).expanduser()
    if not state_dir.is_absolute():
        state_dir = (Path.cwd() / state_dir).resolve()
    keys_dir = state_dir / "keys"
    actor_key = keys_dir / f"actor-{actor}.key"
    audit_key = keys_dir / "audit-checkpoint.key"
    env_file = state_dir / "operator_deployment.env"
    manifest_file = state_dir / "deployment-manifest.json"
    registry_file = state_dir / "actor-registry.json"

    # Resolve + pin bridges first: every input gap must surface
    # before any key material exists.
    if build:
        bin_dir = pin.build_binaries(registry)
    if bin_dir is None:
        raise DeployError("bin_dir_or_build_required")
    env = pin.pin_env(registry, Path(bin_dir))
    extras = {
        "OSIRIS_PAPER_BROKER_CREDENTIAL_FILE":
            paper_broker_credential_file
            or os.environ.get("OSIRIS_PAPER_BROKER_CREDENTIAL_FILE", ""),
        "OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR":
            paper_broker_state_dir
            or os.environ.get("OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR", ""),
    }
    for key, value in extras.items():
        if value.strip():
            env[key] = value.strip()
    missing = [b["name"] for b in registry["bridges"]
               for e in b.get("extra_env", []) if not env.get(e, "").strip()]
    if missing:
        raise DeployError(
            "extra_env_missing_before_provision:"
            + ",".join(sorted(set(missing))))

    existing = [p for p in (actor_key, audit_key) if p.exists()
                or p.is_symlink()]
    if existing and not reuse_existing_keys:
        raise DeployError(
            "key_file_exists_refusing_overwrite:"
            + ",".join(str(p) for p in existing)
            + " (pass --reuse-existing-keys to re-pin in place)")
    if reuse_existing_keys:
        for path in (actor_key, audit_key):
            problem = _seed_file_problem(path)
            if problem:
                raise DeployError(f"reuse_key_invalid:{path}:{problem}")
    for target in (env_file, manifest_file, registry_file):
        if target.exists() and not force:
            raise DeployError(f"output_exists_use_force:{target}")

    _ensure_private_dir(state_dir)
    _ensure_private_dir(keys_dir)
    _ensure_private_dir(state_dir / "anchors")
    created: list[Path] = []
    try:
        for path in (actor_key, audit_key):
            if not path.exists():
                _generate_key_file(path)
                created.append(path)
        actor_public = _actor_probe(env, actor=actor, roles=roles,
                                    key_file=actor_key)
        audit_public = _audit_probe(env, signer_id=audit_signer_id,
                                    key_file=audit_key)
        if actor_public == audit_public:
            raise DeployError("actor_and_audit_keys_must_differ")
    except BaseException:
        for path in created:  # leave no half-provisioned key material
            path.unlink(missing_ok=True)
        raise

    env.update({
        "OSIRIS_ACTOR_KEY_FILE": str(actor_key),
        "OSIRIS_ACTOR_PUBLIC_KEY_HEX": actor_public,
        "OSIRIS_ACTOR_REGISTRY_FILE": str(registry_file),
        "OSIRIS_AUDIT_CHECKPOINT_KEY_FILE": str(audit_key),
        "OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID": audit_signer_id,
        "OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX": audit_public,
        "OSIRIS_AUDIT_ACTOR": actor,
        "OSIRIS_AUDIT_ANCHOR_PATH": str(state_dir / "anchors" / "phase16.json"),
        "OSIRIS_OPERATOR_DEPLOYMENT_MANIFEST": str(manifest_file),
    })
    manifest = {
        "schema": SCHEMA,
        "live_trading_authorized": False,
        "actor": {
            "id": actor, "roles": roles,
            "public_key_hex": actor_public,
            "public_key_sha256": _public_key_digest(actor_public),
            "key_file": str(actor_key),
        },
        "audit_checkpoint": {
            "signer_id": audit_signer_id,
            "public_key_hex": audit_public,
            "public_key_sha256": _public_key_digest(audit_public),
            "key_file": str(audit_key),
        },
        "rust_bridges": {
            b["name"]: {"binary": b["binary"],
                        "sha256": env[b["sha256_env"]]}
            for b in registry["bridges"]
        },
        "env_file": str(env_file),
    }
    actor_registry = {
        "schema": "osiris.actor-registry.v1",
        "live_trading_authorized": False,
        "actors": [{
            "actor": actor, "public_key_hex": actor_public,
            "public_key_sha256": _public_key_digest(actor_public),
            "roles": roles, "revoked": False,
        }],
    }
    _write_atomic(registry_file,
                  json.dumps(actor_registry, indent=2, sort_keys=True) + "\n",
                  0o644)
    _write_atomic(manifest_file,
                  json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                  0o644)
    env_lines = [
        "# Generated by scripts/operator_deployment_preflight.py provision.",
        "# Paper-only: live_trading_authorized=false. Mode 0600; never commit.",
    ] + [f"{k}={shlex.quote(env[k])}" for k in sorted(env)]
    _write_atomic(env_file, "\n".join(env_lines) + "\n", 0o600)

    report = verify(env_file=env_file, registry=registry)
    if not report["ready"]:
        raise DeployError(
            "provisioned_but_verify_failed:" + ",".join(report["failures"]))
    return {
        "schema": SCHEMA, "ready": True, "live_trading_authorized": False,
        "state_dir": str(state_dir), "env_file": str(env_file),
        "manifest": str(manifest_file),
        "actor": manifest["actor"], "audit_checkpoint":
            manifest["audit_checkpoint"],
        "rust_bridges_pinned": len(registry["bridges"]),
        "keys_generated": [str(p) for p in created],
        "keys_reused": [str(p) for p in (actor_key, audit_key)
                        if p not in created],
        "next": f"set -a; . {env_file}; set +a  # then start the stack; "
                f"re-check any time: python3 "
                f"scripts/operator_deployment_preflight.py verify "
                f"--env-file {env_file}",
    }


def verify(*, env_file: Path, registry: dict | None = None) -> dict:
    registry = registry if registry is not None else pin.load_registry()
    failures: list[str] = []
    env_file = Path(env_file)
    if env_file.is_symlink() or not env_file.is_file():
        return {"schema": SCHEMA, "ready": False,
                "live_trading_authorized": False,
                "failures": ["env_file_missing_or_symlink"]}
    if stat.S_IMODE(env_file.stat().st_mode) != 0o600:
        failures.append("env_file_mode_not_0600")
    try:
        env = pin.parse_env_file(env_file)
    except (pin.PinError, OSError) as exc:
        return {"schema": SCHEMA, "ready": False,
                "live_trading_authorized": False,
                "failures": failures + [f"env_file_unparseable:{exc}"]}
    if any(_PLACEHOLDER in v for v in env.values()):
        failures.append("env_placeholder_present")
    bridge_report = pin.check_env(registry, env)
    failures.extend(f"bridge:{f}" for f in bridge_report["failures"])

    # Paper-broker paths: stat only, contents never read here.
    credential = env.get("OSIRIS_PAPER_BROKER_CREDENTIAL_FILE", "").strip()
    if credential:
        problem = _key_file_problem(Path(credential))
        if problem:
            failures.append(f"paper_broker_credential:{problem}")
    broker_state = env.get(
        "OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR", "").strip()
    if broker_state and not Path(broker_state).is_dir():
        failures.append("paper_broker_state_dir_missing")

    manifest = None
    manifest_path = env.get("OSIRIS_OPERATOR_DEPLOYMENT_MANIFEST", "").strip()
    if not manifest_path:
        failures.append("manifest_env_missing")
    else:
        try:
            manifest = json.loads(
                Path(manifest_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            failures.append("manifest_unreadable")
    actor_id = roles = signer_id = None
    if isinstance(manifest, dict):
        if manifest.get("schema") != SCHEMA:
            failures.append("manifest_schema_invalid")
        if manifest.get("live_trading_authorized") is not False:
            failures.append("manifest_live_trading_must_be_false")
        actor = manifest.get("actor") or {}
        audit = manifest.get("audit_checkpoint") or {}
        actor_id, roles = actor.get("id"), actor.get("roles")
        signer_id = audit.get("signer_id")
        pins = {
            "actor": (actor.get("public_key_hex"),
                      env.get("OSIRIS_ACTOR_PUBLIC_KEY_HEX", "")),
            "audit": (audit.get("public_key_hex"),
                      env.get("OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX", "")),
        }
        for label, (pinned, in_env) in pins.items():
            if not _HEX64_RE.match(str(pinned)) or pinned != in_env.strip():
                failures.append(f"{label}_public_key_pin_mismatch")
            elif (actor if label == "actor" else audit).get(
                    "public_key_sha256") != _public_key_digest(pinned):
                failures.append(f"{label}_public_key_digest_mismatch")
        if pins["actor"][0] and pins["actor"][0] == pins["audit"][0]:
            failures.append("actor_and_audit_keys_must_differ")
        if signer_id != env.get("OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID", "").strip():
            failures.append("audit_signer_id_mismatch")
        if actor_id != env.get("OSIRIS_AUDIT_ACTOR", "").strip():
            failures.append("audit_actor_mismatch")
        manifest_bridges = manifest.get("rust_bridges") or {}
        for bridge in registry["bridges"]:
            entry = manifest_bridges.get(bridge["name"]) or {}
            if entry.get("sha256") != env.get(bridge["sha256_env"], "").strip():
                failures.append(f"manifest_bridge_pin_mismatch:{bridge['name']}")
        # Actor registry file must pin the same public key/roles.
        registry_path = env.get("OSIRIS_ACTOR_REGISTRY_FILE", "").strip()
        try:
            actor_registry = json.loads(
                Path(registry_path).read_text(encoding="utf-8"))
            entries = actor_registry["actors"]
            match = [e for e in entries if e.get("actor") == actor_id]
            if (actor_registry.get("live_trading_authorized") is not False
                    or len(match) != 1
                    or match[0].get("public_key_hex") != pins["actor"][0]
                    or match[0].get("roles") != roles
                    or match[0].get("revoked") is not False):
                failures.append("actor_registry_pin_mismatch")
        except (OSError, ValueError, KeyError, TypeError):
            failures.append("actor_registry_unreadable")

    for label, key_env in (("actor", "OSIRIS_ACTOR_KEY_FILE"),
                           ("audit", "OSIRIS_AUDIT_CHECKPOINT_KEY_FILE")):
        value = env.get(key_env, "").strip()
        if not value:
            failures.append(f"{label}_key_env_missing")
        else:
            problem = _seed_file_problem(Path(value))
            if problem:
                failures.append(f"{label}:{problem}")

    # Live Rust probes only when everything static already agrees, so
    # a tampered pin is reported as a pin failure, not masked.
    if not failures:
        try:
            actor_public = _actor_probe(
                env, actor=actor_id, roles=list(roles),
                key_file=Path(env["OSIRIS_ACTOR_KEY_FILE"]))
            if actor_public != env["OSIRIS_ACTOR_PUBLIC_KEY_HEX"].strip():
                failures.append("actor_probe_public_key_mismatch")
            audit_public = _audit_probe(
                env, signer_id=signer_id,
                key_file=Path(env["OSIRIS_AUDIT_CHECKPOINT_KEY_FILE"]))
            if audit_public != env[
                    "OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX"].strip():
                failures.append("audit_probe_public_key_mismatch")
        except DeployError as exc:
            failures.append(str(exc))
    return {
        "schema": SCHEMA, "ready": not failures,
        "live_trading_authorized": False,
        "bridges_ready": bridge_report["ready"],
        "actor": actor_id, "audit_signer_id": signer_id,
        "failures": failures,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_prov = sub.add_parser(
        "provision", help="build/pin bridges + generate keys + verify")
    p_prov.add_argument("--state-dir", type=Path, required=True)
    p_prov.add_argument("--bin-dir", type=Path,
                        help="already-built bridge binaries "
                             "(default: cargo build --release --locked)")
    p_prov.add_argument("--actor", default="osiris-operator")
    p_prov.add_argument("--role", action="append", dest="roles",
                        choices=ROLES,
                        help="actor role grant (repeatable; "
                             "default: observation)")
    p_prov.add_argument("--audit-signer-id",
                        default="osiris-audit-checkpoint")
    p_prov.add_argument("--paper-broker-credential-file", default="")
    p_prov.add_argument("--paper-broker-state-dir", default="")
    p_prov.add_argument("--reuse-existing-keys", action="store_true",
                        help="re-pin existing 0600 keys instead of "
                             "generating (keys are never overwritten)")
    p_prov.add_argument("--force", action="store_true",
                        help="overwrite env/manifest/registry outputs "
                             "(never key files)")
    p_verify = sub.add_parser("verify", help="fail-closed preflight")
    p_verify.add_argument("--env-file", type=Path, required=True)
    p_template = sub.add_parser("template", help="print env template")
    p_template.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        registry = pin.load_registry()
        if args.command == "template":
            text = render_template(registry)
            if args.out:
                if args.out.exists():
                    raise DeployError(f"output_exists:{args.out}")
                args.out.write_text(text, encoding="utf-8")
            else:
                print(text, end="")
            return 0
        if args.command == "provision":
            report = provision(
                state_dir=args.state_dir, bin_dir=args.bin_dir,
                build=args.bin_dir is None, actor=args.actor,
                roles=args.roles or ["observation"],
                audit_signer_id=args.audit_signer_id,
                paper_broker_credential_file=
                args.paper_broker_credential_file,
                paper_broker_state_dir=args.paper_broker_state_dir,
                reuse_existing_keys=args.reuse_existing_keys,
                force=args.force, registry=registry)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        report = verify(env_file=args.env_file, registry=registry)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["ready"] else 1
    except (DeployError, pin.PinError, subprocess.CalledProcessError,
            OSError) as exc:
        print(json.dumps({
            "ready": False, "live_trading_authorized": False,
            "failures": [str(exc)],
        }, indent=2, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
