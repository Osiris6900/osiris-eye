#!/usr/bin/env python3
"""Fail closed when the P2P lock resolves a version below a reviewed fix line.

The patched Hickory, Yamux, and libsqlite3-sys versions are already resolved,
and paste (RUSTSEC-2024-0436) was removed from the lock by vendoring
netlink-packet-core with pastey (see
services/p2p-node/vendor/netlink-packet-core/VENDOR.md). This ratchet stops a
later lock refresh from bringing a vulnerable version, or paste at any
version, back. It is not an OSV scan or a reachability proof.
"""
import argparse
from pathlib import Path
import re
import sys
import tomllib

# Minimum versions OSV records as fixed. Hickory and Yamux were checked against
# api.osv.dev on 2026-11-08. libsqlite3-sys was rechecked on 2026-11-09:
# RUSTSEC-2026-0459 / CVE-2026-119375 is fixed in 0.39.0 (bundled SQLite 3.54.0).
FLOORS = (
    ("hickory-proto", "0.26.1", "RUSTSEC-2026-0118 / RUSTSEC-2026-0119"),
    ("hickory-resolver", "0.26.2", "GHSA-5j98-2g5x-46v6 / GHSA-6f2x-v7q7-m7m5"),
    ("hickory-net", "0.26.1", "RUSTSEC-2026-0120 / GHSA-3v94-mw7p-v465"),
    ("yamux", "0.13.10", "GHSA-vxx9-2994-q338 / CVE-2026-32314"),
    ("libsqlite3-sys", "0.39.0", "RUSTSEC-2026-0459 / CVE-2026-119375"),
    ("snow", "0.10.2", "RUSTSEC-2026-0626"),
    ("curve25519-dalek", "5.1.0", "RUSTSEC-2026-0620"),
    ("serde_json", "1.0.157", "RUSTSEC-2026-0649 / RUSTSEC-2026-0650 / RUSTSEC-2026-0659"),
    # webbrowser entered via egui-winit in eframe 0.27; fixed in 1.2.2
    # (checked against api.osv.dev on 2026-12-22). eframe 0.38 drops it.
    ("webbrowser", "1.2.2", "RUSTSEC-2026-0257 / GHSA-2ph8-5cr8-hr33"),
)
CARGO_REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
# Every Cargo.lock in the tree: invoking the ratchet on one repo lock
# checks all of them, so a vulnerable version cannot hide in a lock the
# workflow does not name explicitly.
KNOWN_LOCKS = (
    "apps/angel-desktop/Cargo.lock",
    "services/p2p-node/Cargo.lock",
    "services/p2p-node/fuzz/Cargo.lock",
    "crates/native-feed/Cargo.lock",
    "crates/risk-kernel/Cargo.lock",
)

# RUSTSEC-2024-0436 covers every paste release and names no fixed version.
# paste was eliminated from the lock (vendored netlink-packet-core uses
# pastey), so any locked paste version is now blocked, not just reviewed.
BLOCKED_ANY_VERSION = {
    "paste": "RUSTSEC-2024-0436 (unmaintained; no fixed crates.io release)",
    # ttf-parser entered via ab_glyph/epaint in eframe 0.27; unmaintained
    # with no fixed release. eframe 0.38 uses skrifa/read-fonts instead.
    "ttf-parser": "RUSTSEC-2026-0192 (unmaintained; no fixed crates.io release)",
}


# Stable dotted releases only. Pre-releases, build metadata, leading zeros,
# and any other string are not treated as meeting a fix line.
_STABLE_VERSION = re.compile(r"^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))*$")


def stable_key(version):
    if isinstance(version, str) and _STABLE_VERSION.fullmatch(version):
        return tuple(int(part) for part in version.split("."))
    return None


def below_fix_line(version, floor):
    got = stable_key(version)
    if got is None:
        return True
    return got < stable_key(floor)


def inspect(lock):
    packages = lock.get("package")
    if not isinstance(packages, list):
        raise ValueError("Cargo lock missing package list")
    found = []
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError("Cargo lock package entry is not a table")
        name = package.get("name")
        version = package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError("Cargo lock package is missing a name or version")
        # A version claim is only bound to the reviewed crates.io release
        # when the lock records the registry source and its checksum. A
        # git/path/vendored copy named e.g. hickory-proto 0.26.1 could
        # contain the vulnerable code under a fixed version number.
        source = package.get("source")
        checksum = package.get("checksum")
        registry_bound = (
            source == CARGO_REGISTRY
            and isinstance(checksum, str)
            and len(checksum) == 64
            and all(c in "0123456789abcdef" for c in checksum)
        )
        found.append((name, version, registry_bound))
    blocked = [
        (name, version, floor, advisory)
        for name, version, _bound in found
        for crate, floor, advisory in FLOORS
        if name == crate and below_fix_line(version, floor)
    ]
    blocked += [
        (
            name,
            version,
            None,
            f"{advisory} (non-registry or unchecksummed source; the locked "
            "version is not bound to the reviewed crates.io release)",
        )
        for name, version, bound in found
        for crate, _floor, advisory in FLOORS
        if name == crate and not bound and not below_fix_line(version, _floor)
    ]
    blocked += [
        (name, version, None, advisory)
        for name, version, _bound in found
        if (advisory := BLOCKED_ANY_VERSION.get(name))
    ]
    # No maintenance-only crates are currently tolerated in this lock; the
    # second return value is kept so callers cannot silently re-add one.
    return blocked, []


def _expand_known_locks(lockfiles):
    """Add sibling repo locks when invoked on a lock inside this repo."""
    expanded = list(lockfiles)
    for lockfile in lockfiles:
        for ancestor in Path(lockfile).resolve().parents:
            if (ancestor / ".github" / "workflows").is_dir():
                for relative in KNOWN_LOCKS:
                    candidate = ancestor / relative
                    if candidate.is_file() and candidate not in expanded:
                        expanded.append(candidate)
                break
    return expanded


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("lockfile", type=Path, nargs="+")
    args = parser.parse_args()
    blocked_all = []
    for lockfile in _expand_known_locks(args.lockfile):
        try:
            blocked, maintenance = inspect(tomllib.loads(lockfile.read_text()))
        except (OSError, ValueError) as exc:
            print("BLOCK: cannot inspect lock:", lockfile, exc)
            return 2
        blocked_all.extend(blocked)
        for name, version, advisory in maintenance:
            print(f"REVIEW: {name} {version}: {advisory}")
    for name, version, floor, advisory in blocked_all:
        if floor is None:
            print(f"BLOCK: {name} {version}: {advisory}")
        elif stable_key(version) is None:
            print(f"BLOCK: {name} {version}: {advisory} (not a stable release; fix line is {floor})")
        else:
            print(f"BLOCK: {name} {version}: {advisory} (fixed in {floor})")
    if blocked_all:
        return 1
    print("Known-version ratchet passed; full security scan and review still required")
    return 0


if __name__ == "__main__":
    sys.exit(main())
