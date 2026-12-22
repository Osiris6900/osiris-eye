#!/usr/bin/env python3
"""Keep the T01 paste disposition visible, regression-proof, and unaccepted.

paste (RUSTSEC-2024-0436) has no fixed crates.io release; it was eliminated
from the locks by vendoring netlink-packet-core with pastey (see
services/p2p-node/vendor/netlink-packet-core/VENDOR.md). This check fails if
the locks and the retained advisory report disagree about that crate, or if
T01 is marked implemented while paste is locked again. It never accepts T01,
a SBOM, or provenance. A passing run is not independent review of the
vendored disposition.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADVISORY = ROOT / "docs" / "P2P_DEPENDENCY_ADVISORIES.json"
GATE = ROOT / "docs" / "release-gate-status.json"
def discover_locks(root: Path = ROOT) -> list[Path]:
    """Every Cargo.lock in the repository (a fixed list missed the fuzz root)."""
    return sorted(
        path for path in root.rglob("Cargo.lock")
        if not {".git", "target", "node_modules"} & set(path.relative_to(root).parts)
    )


LOCKS = tuple(discover_locks())
PASTE_ADVISORY = "RUSTSEC-2024-0436"


def _strict_json(path: Path) -> dict:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{path}: duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError(f"{path}: non-finite JSON constant: {value}")

    document = json.loads(
        path.read_text(), object_pairs_hook=unique_object,
        parse_constant=invalid_constant,
    )
    if not isinstance(document, dict):
        raise ValueError(f"{path}: JSON evidence must be an object")
    return document


def paste_in_lock(text: str) -> set[str]:
    packages = tomllib.loads(text).get("package")
    if not isinstance(packages, list):
        raise ValueError("Cargo lock missing package list")
    versions = set()
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError("Cargo lock package entry is not a table")
        if package.get("name") != "paste":
            continue
        version = package.get("version")
        if not isinstance(version, str) or not version:
            raise ValueError("paste entry is missing a version")
        versions.add(version)
    return versions


def paste_in_report(report: dict) -> set[str]:
    findings = report.get("findings")
    if not isinstance(findings, list):
        raise ValueError("advisory report is missing findings")
    versions = set()
    for finding in findings:
        if not isinstance(finding, dict) or finding.get("name") != "paste":
            continue
        if finding.get("classification") != "maintenance-only":
            raise ValueError("paste finding must stay classified maintenance-only")
        ids = finding.get("ids")
        if not isinstance(ids, list) or PASTE_ADVISORY not in ids:
            raise ValueError(f"paste finding must cite {PASTE_ADVISORY}")
        version = finding.get("version")
        if not isinstance(version, str) or not version:
            raise ValueError("paste finding is missing a version")
        versions.add(version)
    return versions


def t01_item(gate: dict) -> dict:
    items = gate.get("items")
    if not isinstance(items, list):
        raise ValueError("release gate inventory is missing items")
    matches = [item for item in items if isinstance(item, dict) and item.get("id") == "T01"]
    if len(matches) != 1:
        raise ValueError("release gate inventory must contain exactly one T01 item")
    return matches[0]


def evaluate(locked: set[str], reported: set[str], gate: dict) -> dict:
    if gate.get("live_trading_authorized") is not False:
        raise ValueError("live_trading_authorized must stay false")
    item = t01_item(gate)
    implemented = item.get("status") == "Implemented with evidence" or item.get("acceptance_satisfied") is True
    if locked != reported:
        raise ValueError(
            f"paste versions disagree: lock={sorted(locked)} report={sorted(reported)}"
        )
    if locked and implemented:
        raise ValueError(
            "T01 cannot be implemented while paste remains in a locked dependency"
        )
    return {
        "schema": "osiris.t01-residual.v1",
        "t01_accepted": False,
        "live_trading_authorized": False,
        "paste_versions": sorted(locked),
        "advisory_id": PASTE_ADVISORY if locked else None,
        "t01_status": item.get("status"),
        "blocks_t01_implemented": bool(locked),
        "independent_audit": False,
        "boundary": "residual_visibility_only",
    }


VENDOR_DIR = ROOT / "services" / "p2p-node" / "vendor" / "netlink-packet-core"
UPSTREAM_CHECKSUM = (
    "b897d7bd4f0af82e68d40d0344cf37e97f9c97ddf74a098de3e4da05e96ca395"
)


def vendored_evaluate(root: Path = ROOT) -> dict:
    """Verify the vendored netlink-packet-core disposition is intact.

    The crate is path-sourced, so neither the OSV scan nor a registry
    checksum covers its bytes. This check pins them instead: every file
    must match SHA256SUMS, the dependency must stay pastey-only, both
    manifests must keep the [patch.crates-io] entry, and both lockfiles
    must resolve it as a path package (no source/checksum) beside pastey.
    It does not prove the tree equals upstream 0.8.2 beyond the two
    documented line changes; that is for the independent reviewer (#323).
    """
    vendor = root / "services" / "p2p-node" / "vendor" / "netlink-packet-core"
    manifest = {}
    for line in (vendor / "SHA256SUMS").read_text().splitlines():
        digest, sep, rel = line.partition("  ")
        if not sep or not re.fullmatch(r"[0-9a-f]{64}", digest) or rel in manifest:
            raise ValueError(f"vendored SHA256SUMS line is malformed: {line!r}")
        manifest[rel] = digest
    actual = {
        path.relative_to(vendor).as_posix()
        for path in vendor.rglob("*")
        if path.is_file() and path.name != "SHA256SUMS"
    }
    if set(manifest) != actual:
        raise ValueError(
            f"vendored file set disagrees with SHA256SUMS: "
            f"unlisted={sorted(actual - set(manifest))} "
            f"missing={sorted(set(manifest) - actual)}"
        )
    for rel, digest in manifest.items():
        if hashlib.sha256((vendor / rel).read_bytes()).hexdigest() != digest:
            raise ValueError(f"vendored file hash mismatch: {rel}")
    cargo = tomllib.loads((vendor / "Cargo.toml").read_text())
    package = cargo.get("package", {})
    if package.get("name") != "netlink-packet-core" \
            or package.get("version") != "0.8.2" \
            or package.get("publish") is not False:
        raise ValueError("vendored Cargo.toml identity/publish guard changed")
    dependencies = cargo.get("dependencies", {})
    if "paste" in dependencies or "pastey" not in dependencies:
        raise ValueError("vendored crate must depend on pastey, never paste")
    for source in (vendor / "src").glob("*.rs"):
        text = source.read_text()
        if "use paste::" in text or "pub use paste::" in text:
            raise ValueError(f"vendored source reintroduced paste: {source.name}")
    vendor_md = (vendor / "VENDOR.md").read_text()
    for required in (UPSTREAM_CHECKSUM, "Removal condition", "SHA256SUMS"):
        if required not in vendor_md:
            raise ValueError(f"VENDOR.md is missing disposition record: {required}")
    provenance = json.loads(
        (root / "docs" / "CRATE_LICENSE_PROVENANCE.json").read_text()
    )
    entry = provenance.get("crates", {}).get("netlink-packet-core@0.8.2", {})
    if entry.get("checksum") != UPSTREAM_CHECKSUM:
        raise ValueError("crate provenance checksum disagrees with VENDOR.md")
    for manifest_path in (
        root / "services" / "p2p-node" / "Cargo.toml",
        root / "services" / "p2p-node" / "fuzz" / "Cargo.toml",
    ):
        patch = tomllib.loads(manifest_path.read_text()).get("patch", {})
        patched = patch.get("crates-io", {}).get("netlink-packet-core", {})
        if "vendor/netlink-packet-core" not in str(patched.get("path", "")):
            raise ValueError(f"[patch.crates-io] vendoring missing: {manifest_path}")
    for lock_path in (
        root / "services" / "p2p-node" / "Cargo.lock",
        root / "services" / "p2p-node" / "fuzz" / "Cargo.lock",
    ):
        packages = tomllib.loads(lock_path.read_text()).get("package", [])
        by_name = {}
        for pkg in packages:
            if isinstance(pkg, dict):
                by_name.setdefault(pkg.get("name"), []).append(pkg)
        vendored_pkgs = by_name.get("netlink-packet-core", [])
        if len(vendored_pkgs) != 1 or vendored_pkgs[0].get("version") != "0.8.2" \
                or "source" in vendored_pkgs[0] or "checksum" in vendored_pkgs[0]:
            raise ValueError(
                f"lockfile must resolve one path-sourced netlink-packet-core "
                f"0.8.2 with no registry source/checksum: {lock_path}"
            )
        if "paste" in by_name or "pastey" not in by_name:
            raise ValueError(f"lockfile paste/pastey disposition changed: {lock_path}")
    return {
        "vendored_crate": "netlink-packet-core@0.8.2",
        "vendored_files_hashed": len(manifest),
        "vendored_upstream_checksum": UPSTREAM_CHECKSUM,
        "vendored_disposition_verified": True,
        "vendored_matches_upstream_proven": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--advisory", type=Path, default=ADVISORY)
    parser.add_argument("--gate", type=Path, default=GATE)
    args = parser.parse_args()
    try:
        locks = discover_locks()
        if not locks:
            raise ValueError("no Cargo.lock found in repository")
        locked: set[str] = set()
        for path in locks:
            locked.update(paste_in_lock(path.read_text()))
        report = _strict_json(args.advisory)
        gate = _strict_json(args.gate)
        result = evaluate(locked, paste_in_report(report), gate)
        result.update(vendored_evaluate())
    except (OSError, ValueError, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        print(f"BLOCK: {exc}")
        return 1
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if result["t01_accepted"] or result["live_trading_authorized"] or result["independent_audit"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
