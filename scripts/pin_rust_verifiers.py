#!/usr/bin/env python3
"""Build, digest-pin and preflight every Rust verifier bridge (paper-only).

The bridges themselves (``osiris_api/*_rust*.py`` etc.) already fail
closed *when configured*, but nothing built the binaries, pinned their
digests, or forced ``REQUIRED=1`` at deployment time -- so a deployment
could silently run Python-only. This tool closes that gap:

- ``build``  cargo-builds (``--release --locked``) every binary in
  ``config/rust_verifier_bridges.json`` and then pins it.
- ``pin``    hashes already-built binaries in ``--bin-dir`` and writes an
  env file with ``<PREFIX>_BIN``, ``<PREFIX>_SHA256`` and
  ``<PREFIX>_REQUIRED=1`` for every bridge (atomic, mode 0600).
- ``check``  deployment preflight: every bridge must have REQUIRED=1, an
  existing executable binary, a SHA-256 matching the pinned digest, and
  any extra env present. Anything else exits 1 (fail closed). Extra env
  values are checked for presence only and never read or printed (the
  paper-broker credential file is never opened here).
- ``list``   prints the registry.

Registry drift is also fail-closed: the registry must name a real cargo
manifest, a real ``src/bin/<binary>.rs``, and a Python bridge module
that literally contains the three env names.

Nothing here authorizes live trading: ``live_trading_authorized`` is
always ``false`` in every report.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = ROOT / "config" / "rust_verifier_bridges.json"
SCHEMA = "osiris.rust-verifier-bridges.v1"
_ENV_RE = re.compile(r"^OSIRIS_[A-Z0-9_]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_BIN_RE = re.compile(r"^[a-z][a-z0-9-]*$")


class PinError(ValueError):
    """Registry or pinning input is invalid; deployment must not start."""


def load_registry(path: Path = DEFAULT_REGISTRY, root: Path = ROOT) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PinError(f"registry_unreadable:{path}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise PinError("registry_schema_invalid")
    if data.get("live_trading_authorized") is not False:
        raise PinError("registry_live_trading_must_be_false")
    bridges = data.get("bridges")
    if not isinstance(bridges, list) or not bridges:
        raise PinError("registry_bridges_empty")
    seen_names, seen_bins, seen_envs = set(), set(), set()
    for bridge in bridges:
        if not isinstance(bridge, dict):
            raise PinError("registry_bridge_not_object")
        name = bridge.get("name", "")
        binary = bridge.get("binary", "")
        if not _NAME_RE.match(str(name)) or name in seen_names:
            raise PinError(f"registry_bridge_name_invalid:{name}")
        if not _BIN_RE.match(str(binary)) or binary in seen_bins:
            raise PinError(f"registry_binary_invalid:{binary}")
        seen_names.add(name)
        seen_bins.add(binary)
        for key in ("bin_env", "sha256_env", "required_env"):
            env = bridge.get(key, "")
            if not _ENV_RE.match(str(env)) or env in seen_envs:
                raise PinError(f"registry_env_invalid:{name}:{key}")
            seen_envs.add(env)
        if not bridge["required_env"].endswith("_REQUIRED"):
            raise PinError(f"registry_required_env_invalid:{name}")
        extra = bridge.get("extra_env", [])
        if not isinstance(extra, list) or any(
                not _ENV_RE.match(str(e)) or e in seen_envs for e in extra):
            raise PinError(f"registry_extra_env_invalid:{name}")
        seen_envs.update(extra)
        manifest = root / str(bridge.get("cargo_manifest", ""))
        module = root / str(bridge.get("python_module", ""))
        if not manifest.is_file():
            raise PinError(f"registry_manifest_missing:{name}")
        bin_source = manifest.parent / "src" / "bin" / f"{binary}.rs"
        if not bin_source.is_file():
            raise PinError(f"registry_bin_source_missing:{name}:{binary}")
        if not module.is_file():
            raise PinError(f"registry_python_module_missing:{name}")
        text = module.read_text(encoding="utf-8", errors="strict")
        for key in ("bin_env", "sha256_env", "required_env", *extra):
            env = bridge[key] if key in bridge else key
            if env not in text:
                raise PinError(f"registry_env_drift:{name}:{env}")
    return data


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pinned_binary(path: Path, name: str) -> Path:
    # Reject symlinks: pin the real file so a swapped link cannot change
    # what runs after the digest was taken.
    if path.is_symlink() or not path.is_file():
        raise PinError(f"binary_missing_or_symlink:{name}:{path}")
    if not os.access(path, os.X_OK):
        raise PinError(f"binary_not_executable:{name}:{path}")
    return path.resolve(strict=True)


def pin_env(registry: dict, bin_dir: Path) -> dict[str, str]:
    """Return the deployment env pinning every bridge in ``bin_dir``."""
    env: dict[str, str] = {}
    for bridge in registry["bridges"]:
        binary = _pinned_binary(Path(bin_dir) / bridge["binary"],
                                bridge["name"])
        env[bridge["bin_env"]] = str(binary)
        env[bridge["sha256_env"]] = sha256_file(binary)
        env[bridge["required_env"]] = "1"
        # Carry operator-set extra env (paths only, e.g. the paper-broker
        # credential file path) into the pinned env file; never read the
        # files they point at. Missing extra env stays missing so the
        # preflight fails closed until the operator sets it.
        for extra in bridge.get("extra_env", []):
            if os.environ.get(extra, "").strip():
                env[extra] = os.environ[extra].strip()
    return env


def render_env_file(env: dict[str, str]) -> str:
    lines = [
        "# Generated by scripts/pin_rust_verifiers.py -- do not edit by hand.",
        "# Paper-only: live_trading_authorized=false. Re-pin after every rebuild.",
    ]
    for key in sorted(env):
        lines.append(f"{key}={shlex.quote(env[key])}")
    return "\n".join(lines) + "\n"


def write_env_file(path: Path, env: dict[str, str], force: bool = False) -> None:
    path = Path(path)
    if path.exists() and not force:
        raise PinError(f"env_file_exists_use_force:{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".rust-verifiers-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(render_env_file(env))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        if not sep or not _ENV_RE.match(key.strip()):
            raise PinError(f"env_file_line_invalid:{raw[:40]}")
        parts = shlex.split(value.strip())
        env[key.strip()] = parts[0] if parts else ""
    return env


def check_env(registry: dict, env: dict[str, str]) -> dict:
    """Fail-closed deployment preflight over an env mapping."""
    failures: list[str] = []
    bridges: dict[str, dict] = {}
    for bridge in registry["bridges"]:
        name = bridge["name"]
        reasons: list[str] = []
        if env.get(bridge["required_env"], "").strip() != "1":
            reasons.append("required_not_1")
        bin_value = env.get(bridge["bin_env"], "").strip()
        sha_value = env.get(bridge["sha256_env"], "").strip().lower()
        if not bin_value:
            reasons.append("bin_env_missing")
        if not _SHA_RE.match(sha_value):
            reasons.append("sha256_env_invalid")
        if bin_value and _SHA_RE.match(sha_value):
            path = Path(bin_value)
            try:
                pinned = _pinned_binary(path, name)
            except PinError:
                reasons.append("binary_missing_or_not_executable")
            else:
                if sha256_file(pinned) != sha_value:
                    reasons.append("binary_digest_mismatch")
        for extra in bridge.get("extra_env", []):
            if not env.get(extra, "").strip():
                reasons.append(f"extra_env_missing:{extra}")
        bridges[name] = {"binary": bridge["binary"], "ok": not reasons,
                         "reasons": reasons}
        failures.extend(f"{name}:{r}" for r in reasons)
    return {
        "schema": "osiris.rust-verifier-preflight.v1",
        "ready": not failures,
        "live_trading_authorized": False,
        "bridges": bridges,
        "failures": failures,
    }


def build_binaries(registry: dict, root: Path = ROOT,
                   profile: str = "release") -> Path:
    """Cargo-build every registry binary; return the shared bin dir.

    Binaries are copied into ``<root>/target/rust-verifiers/<profile>``
    so ``pin`` sees one directory regardless of each crate's target dir.
    """
    if profile not in ("release", "debug"):
        raise PinError(f"profile_invalid:{profile}")
    by_manifest: dict[str, list[str]] = {}
    for bridge in registry["bridges"]:
        by_manifest.setdefault(bridge["cargo_manifest"], []).append(
            bridge["binary"])
    out_dir = root / "target" / "rust-verifiers" / profile
    out_dir.mkdir(parents=True, exist_ok=True)
    for manifest, binaries in sorted(by_manifest.items()):
        cmd = ["cargo", "build", "--locked", "--manifest-path",
               str(root / manifest)]
        if profile == "release":
            cmd.append("--release")
        for binary in binaries:
            cmd += ["--bin", binary]
        subprocess.run(cmd, check=True)
        target_dir = (root / manifest).parent / "target" / profile
        for binary in binaries:
            built = _pinned_binary(target_dir / binary, binary)
            dest = out_dir / binary
            dest.write_bytes(built.read_bytes())
            dest.chmod(dest.stat().st_mode | stat.S_IXUSR)
    return out_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    p_build = sub.add_parser("build")
    p_build.add_argument("--out", type=Path, required=True)
    p_build.add_argument("--force", action="store_true")
    p_pin = sub.add_parser("pin")
    p_pin.add_argument("--bin-dir", type=Path, required=True)
    p_pin.add_argument("--out", type=Path, required=True)
    p_pin.add_argument("--force", action="store_true")
    p_check = sub.add_parser("check")
    p_check.add_argument("--env-file", type=Path)
    args = parser.parse_args(argv)
    try:
        registry = load_registry(args.registry)
        if args.command == "list":
            print(json.dumps(registry, indent=2, sort_keys=True))
            return 0
        if args.command in ("build", "pin"):
            bin_dir = (build_binaries(registry) if args.command == "build"
                       else args.bin_dir)
            env = pin_env(registry, bin_dir)
            write_env_file(args.out, env, force=args.force)
            print(json.dumps({
                "pinned": sorted(b["name"] for b in registry["bridges"]),
                "env_file": str(args.out),
                "live_trading_authorized": False,
            }, indent=2, sort_keys=True))
            return 0
        env = dict(os.environ)
        if args.env_file:
            env.update(parse_env_file(args.env_file))
        report = check_env(registry, env)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["ready"] else 1
    except (PinError, subprocess.CalledProcessError, OSError) as exc:
        print(json.dumps({
            "ready": False, "live_trading_authorized": False,
            "failures": [str(exc)],
        }, indent=2, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
