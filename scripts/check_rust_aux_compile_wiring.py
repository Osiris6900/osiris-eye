#!/usr/bin/env python3
"""Compile-wiring plan for the two Rust manifests CI does not build yet.

``apps/angel-desktop/Cargo.toml`` (eframe GUI wrapper) and
``services/p2p-node/fuzz/Cargo.toml`` (libFuzzer harnesses) are the only
Cargo manifests registered in ``check_ci_test_coverage.MANIFEST_ALLOWLIST``
instead of being built by a gating workflow. This checker is the
non-workflow half of closing that gap:

- default (static, offline): validate that both manifests, their committed
  lockfiles, the angel bin source, every fuzz target file and at least one
  corpus seed per target are present and mutually consistent, and print the
  exact compile commands. This runs anywhere, including the verify_all
  engineering profile, with no GUI libraries, clang or nightly toolchain.
- ``--execute angel|fuzz|all``: additionally run those compile commands
  (``cargo check --locked`` on stable; verified locally 2026-12-23). The
  angel check needs system GUI dev libraries (x11/wayland/xkbcommon/GL);
  the fuzz check needs a C++ compiler for libfuzzer-sys. A missing cargo is
  a hard failure, never a silent skip.

Compile-checking the fuzz harnesses is not a fuzz campaign: actually
running libFuzzer still needs cargo-fuzz + nightly and is not claimed here.
The gating workflow job that runs these commands on every PR is an owner
apply (the automation App has no ``workflows`` permission); see
docs/RUST_AUX_COMPILE_WIRING.md for the ready-to-apply pack. PAPER-ONLY
throughout; nothing here authorizes live trading.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ANGEL_MANIFEST = "apps/angel-desktop/Cargo.toml"
ANGEL_LOCK = "apps/angel-desktop/Cargo.lock"
ANGEL_BIN_SOURCE = "services/p2p-node/src/angel_desktop.rs"
FUZZ_MANIFEST = "services/p2p-node/fuzz/Cargo.toml"
FUZZ_LOCK = "services/p2p-node/fuzz/Cargo.lock"
FUZZ_TARGETS = (
    "decode_delivery_receipt",
    "decode_encrypted_envelope",
    "decode_gossip_payload",
    "decode_key_binding_handshake",
    "decode_observation",
    "decode_revocation_sync",
)

# Exact compile commands. The workflow pack in
# docs/RUST_AUX_COMPILE_WIRING.md carries these two lines literally so the
# check_ci_test_coverage manifest ratchet can see them; keep them in sync.
COMMANDS = {
    "angel": [
        "cargo", "check", "--locked",
        "--manifest-path", ANGEL_MANIFEST, "--all-targets",
    ],
    "fuzz": [
        "cargo", "check", "--locked",
        "--manifest-path", FUZZ_MANIFEST, "--bins",
    ],
}


def _load_toml(root: Path, rel: str, errors: list[str]) -> dict:
    path = root / rel
    if not path.is_file():
        errors.append(f"missing manifest: {rel}")
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        errors.append(f"unreadable manifest {rel}: {error}")
        return {}


def _check_lock(root: Path, rel: str, errors: list[str]) -> None:
    path = root / rel
    if not path.is_file() or path.stat().st_size == 0:
        errors.append(f"missing or empty committed lockfile: {rel}")


def _check_angel(root: Path, errors: list[str]) -> None:
    manifest = _load_toml(root, ANGEL_MANIFEST, errors)
    _check_lock(root, ANGEL_LOCK, errors)
    if not manifest:
        return
    if manifest.get("package", {}).get("name") != "osiris-angel-desktop":
        errors.append("angel-desktop package name drifted from osiris-angel-desktop")
    bins = manifest.get("bin", [])
    if len(bins) != 1 or bins[0].get("name") != "angel_desktop":
        errors.append("angel-desktop must declare exactly the angel_desktop bin")
    else:
        source = (root / ANGEL_MANIFEST).parent / bins[0].get("path", "")
        try:
            resolved = source.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            resolved = ""
        if resolved != ANGEL_BIN_SOURCE:
            errors.append(
                f"angel_desktop bin path must resolve to {ANGEL_BIN_SOURCE}, "
                f"got {bins[0].get('path')!r}"
            )
        elif not (root / ANGEL_BIN_SOURCE).is_file():
            errors.append(f"missing angel bin source: {ANGEL_BIN_SOURCE}")
    features = manifest.get("features", {})
    if "angel-desktop" not in features.get("default", []):
        errors.append("angel-desktop default features must enable angel-desktop")
    eframe = manifest.get("dependencies", {}).get("eframe", {})
    eframe_features = set(eframe.get("features", [])) if isinstance(eframe, dict) else set()
    missing = {"glow", "x11", "wayland"} - eframe_features
    if missing:
        errors.append(
            "eframe features missing "
            + ", ".join(sorted(missing))
            + " (the CI apt package list in docs/RUST_AUX_COMPILE_WIRING.md "
            "assumes glow+x11+wayland)"
        )


def _check_fuzz(root: Path, errors: list[str]) -> None:
    manifest = _load_toml(root, FUZZ_MANIFEST, errors)
    _check_lock(root, FUZZ_LOCK, errors)
    if not manifest:
        return
    if manifest.get("package", {}).get("name") != "osiris-p2p-node-fuzz":
        errors.append("fuzz package name drifted from osiris-p2p-node-fuzz")
    if manifest.get("package", {}).get("metadata", {}).get("cargo-fuzz") is not True:
        errors.append("fuzz manifest must keep package.metadata cargo-fuzz = true")
    if "workspace" not in manifest:
        errors.append(
            "fuzz manifest must keep its own [workspace] table so the node "
            "cargo test does not build the harnesses"
        )
    deps = manifest.get("dependencies", {})
    if "libfuzzer-sys" not in deps:
        errors.append("fuzz manifest must depend on libfuzzer-sys")
    node = deps.get("osiris-p2p-node", {})
    if not isinstance(node, dict) or node.get("path") != "..":
        errors.append("fuzz manifest must depend on osiris-p2p-node by path ..")
    patch = (
        manifest.get("patch", {}).get("crates-io", {}).get("netlink-packet-core", {})
    )
    if not isinstance(patch, dict) or patch.get("path") != "../vendor/netlink-packet-core":
        errors.append(
            "fuzz manifest must keep the vendored netlink-packet-core patch "
            "(RUSTSEC-2024-0436 paste removal)"
        )

    declared = {bin_.get("name"): bin_.get("path") for bin_ in manifest.get("bin", [])}
    if set(declared) != set(FUZZ_TARGETS):
        errors.append(
            "fuzz [[bin]] targets drifted: declared "
            + ", ".join(sorted(str(name) for name in declared))
            + "; expected "
            + ", ".join(FUZZ_TARGETS)
        )
    targets_dir = root / "services/p2p-node/fuzz/fuzz_targets"
    on_disk = (
        {path.stem for path in targets_dir.glob("*.rs")} if targets_dir.is_dir() else set()
    )
    if on_disk != set(FUZZ_TARGETS):
        errors.append(
            "fuzz_targets/*.rs drifted: on disk "
            + ", ".join(sorted(on_disk))
            + "; expected "
            + ", ".join(FUZZ_TARGETS)
        )
    for name in FUZZ_TARGETS:
        if declared.get(name) != f"fuzz_targets/{name}.rs":
            errors.append(f"fuzz bin {name} path must be fuzz_targets/{name}.rs")
        corpus = root / "services/p2p-node/fuzz/corpus" / name
        seeds = [path for path in corpus.glob("*") if path.is_file()] if corpus.is_dir() else []
        if not seeds:
            errors.append(f"fuzz target {name} has no corpus seed in corpus/{name}/")


def check(root: Path) -> list[str]:
    """Static wiring validation; an empty list means the plan is intact."""
    root = Path(root)
    errors: list[str] = []
    _check_angel(root, errors)
    _check_fuzz(root, errors)
    return errors


def execute(root: Path, which: str, timeout: int = 1800, runner=subprocess.run,
            cargo: str | None = None) -> int:
    """Run the compile command(s). Missing cargo fails closed (exit 2)."""
    names = ["angel", "fuzz"] if which == "all" else [which]
    cargo = cargo if cargo is not None else shutil.which("cargo")
    if cargo is None:
        print(
            "cargo not found on PATH; refusing to report the aux Rust "
            "compile wiring as verified",
            file=sys.stderr,
        )
        return 2
    for name in names:
        command = [cargo, *COMMANDS[name][1:]]
        print("RUN " + " ".join(command), flush=True)
        try:
            result = runner(command, cwd=Path(root), timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"{name} compile check could not run: {error}", file=sys.stderr)
            return 1
        if result.returncode != 0:
            print(f"{name} compile check failed: exit {result.returncode}",
                  file=sys.stderr)
            return result.returncode
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument(
        "--execute", choices=["angel", "fuzz", "all"], default=None,
        help="also run the cargo check command(s); default is static only",
    )
    parser.add_argument("--timeout", type=int, default=1800)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    root = Path(args.root)
    errors = check(root)
    if args.json:
        print(json.dumps({
            "schema": "osiris.rust-aux-compile-wiring.v1",
            "live_trading_authorized": False,
            "fuzz_campaign_claimed": False,
            "commands": {name: " ".join(cmd) for name, cmd in COMMANDS.items()},
            "errors": errors,
        }, indent=2))
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        print(f"Rust aux compile wiring check failed: {len(errors)} gap(s)",
              file=sys.stderr)
        return 1
    if not args.json:
        print(
            "Rust aux compile wiring OK: angel-desktop + 6 fuzz targets "
            "statically consistent; compile with "
            "`python scripts/check_rust_aux_compile_wiring.py --execute all` "
            "(workflow job pending owner apply, see "
            "docs/RUST_AUX_COMPILE_WIRING.md)"
        )
    if args.execute:
        return execute(root, args.execute, timeout=args.timeout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
