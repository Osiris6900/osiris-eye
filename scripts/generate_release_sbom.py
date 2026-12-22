#!/usr/bin/env python3
"""Offline, stdlib-only CycloneDX SBOM from every checked-in lockfile.

Complements generate_dependency_sbom.py (license-enriched, needs a crate
metadata cache / network): this generator never touches the network, covers
ALL lockfiles in the tree (including services/p2p-node/fuzz/Cargo.lock), and
labels its own completeness honestly:

  * components are exactly what the lockfiles resolve -- nothing is fetched,
    so artifact bytes are not re-verified here;
  * licenses are NOT included (use generate_dependency_sbom.py for that);
  * manifests without a sibling lockfile are listed as unresolved, not
    silently dropped;
  * this is not a vulnerability scan and approves no release gate.

Fail-closed: a missing expected lockfile, an unexpected new lockfile, a
malformed entry, an unpinned/unhashed requirement, or conflicting checksums
for the same package abort generation instead of emitting a partial SBOM.
Output is deterministic for identical inputs (sorted components, UUIDv5
serial derived from lockfile hashes, timestamp only from SOURCE_DATE_EPOCH).
PAPER-ONLY project: live_trading_authorized=false is stamped into the SBOM.
"""
from __future__ import annotations

import argparse
import base64
import binascii
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tomllib
from urllib.parse import quote
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from python_lock import parse_hashed_lock  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_LOCKS = (
    "apps/angel-desktop/Cargo.lock",
    "apps/web/package-lock.json",
    "crates/native-feed/Cargo.lock",
    "crates/risk-kernel/Cargo.lock",
    "services/p2p-node/Cargo.lock",
    "services/p2p-node/fuzz/Cargo.lock",
    "services/quant-api/requirements-lock.txt",
)
LOCK_NAMES = {"Cargo.lock", "package-lock.json", "requirements-lock.txt"}
SKIP_DIRS = {".git", "node_modules", "target", "dist", "__pycache__"}
CARGO_REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
COMPLETENESS = (
    "lockfile-resolved components only; licenses not included "
    "(see scripts/generate_dependency_sbom.py); artifact bytes not "
    "re-fetched or re-verified; not a vulnerability scan; "
    "manifests without a lockfile are listed as unresolved"
)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def discover_locks(root: Path) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in filenames:
            if name in LOCK_NAMES:
                found.append(str((Path(dirpath) / name).relative_to(root)))
    return sorted(found)


def unresolved_manifests(root: Path) -> list[str]:
    """Cargo.toml files with no sibling Cargo.lock (deps not lock-resolved)."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        if "Cargo.toml" in filenames and "Cargo.lock" not in filenames:
            out.append(str((Path(dirpath) / "Cargo.toml").relative_to(root)))
    return sorted(out)


def _purl(kind: str, name: str, version: str) -> str:
    return f"pkg:{kind}/{quote(name, safe='@') }@{quote(version, safe='')}"


def _merge(components: dict, comp: dict, source_lock: str) -> None:
    ref = comp["bom-ref"]
    if ref in components:
        existing = components[ref]
        if existing.get("hashes") != comp.get("hashes"):
            raise ValueError(f"conflicting hashes for {ref} across lockfiles")
        props = {p["name"]: p["value"] for p in existing["properties"]}
        sources = sorted(set(props["osiris:source-lockfiles"].split(" ")) | {source_lock})
        for prop in existing["properties"]:
            if prop["name"] == "osiris:source-lockfiles":
                prop["value"] = " ".join(sources)
        return
    comp["properties"] = sorted(
        comp.get("properties", [])
        + [{"name": "osiris:source-lockfiles", "value": source_lock}],
        key=lambda p: p["name"],
    )
    components[ref] = comp


def cargo_components(path: Path, rel: str, components: dict) -> int:
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    packages = doc.get("package")
    if not isinstance(packages, list) or not packages:
        raise ValueError(f"{rel}: Cargo lockfile has no package entries")
    for pkg in packages:
        name, version = pkg.get("name"), pkg.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError(f"{rel}: package without text name/version")
        source = pkg.get("source")
        if source is None:  # workspace/local crate: no registry purl claim
            comp = {
                "type": "library", "bom-ref": f"local:cargo/{name}@{version}",
                "name": name, "version": version, "scope": "required",
                "properties": [{"name": "osiris:local-workspace-package", "value": "true"}],
            }
        elif source == CARGO_REGISTRY:
            checksum = pkg.get("checksum")
            if not isinstance(checksum, str) or len(checksum) != 64:
                raise ValueError(f"{rel}: {name}@{version} missing SHA-256 checksum")
            try:
                bytes.fromhex(checksum)
            except ValueError as err:
                raise ValueError(f"{rel}: {name}@{version} invalid checksum") from err
            ref = _purl("cargo", name, version)
            comp = {
                "type": "library", "bom-ref": ref, "name": name,
                "version": version, "scope": "required", "purl": ref,
                "hashes": [{"alg": "SHA-256", "content": checksum.lower()}],
            }
        else:
            raise ValueError(f"{rel}: unsupported Cargo source for {name}@{version}: {source}")
        _merge(components, comp, rel)
    return len(packages)


def npm_components(path: Path, rel: str, components: dict) -> int:
    doc = json.loads(path.read_text(encoding="utf-8"))
    packages = doc.get("packages")
    if not isinstance(packages, dict) or "" not in packages:
        raise ValueError(f"{rel}: package-lock needs a packages map with root entry")
    count = 0
    for key, pkg in sorted(packages.items()):
        if key == "":
            continue  # the application itself, recorded in metadata
        if not isinstance(pkg, dict):
            raise ValueError(f"{rel}: {key} is not an object")
        name = pkg.get("name") or key.rsplit("node_modules/", 1)[-1]
        version, integrity = pkg.get("version"), pkg.get("integrity")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError(f"{rel}: {key} missing name/version")
        if not isinstance(integrity, str) or "-" not in integrity:
            raise ValueError(f"{rel}: {name}@{version} missing integrity hash (unpinned?)")
        alg, _, b64 = integrity.partition("-")
        cyclonedx_alg = {"sha512": "SHA-512", "sha256": "SHA-256", "sha1": "SHA-1"}.get(alg)
        if cyclonedx_alg is None:
            raise ValueError(f"{rel}: {name}@{version} unsupported integrity alg {alg!r}")
        try:
            digest = base64.b64decode(b64, validate=True).hex()
        except (binascii.Error, ValueError) as err:
            raise ValueError(f"{rel}: {name}@{version} invalid integrity hash") from err
        ref = _purl("npm", name, version)
        _merge(components, {
            "type": "library", "bom-ref": ref, "name": name, "version": version,
            "scope": "optional" if pkg.get("dev") else "required", "purl": ref,
            "hashes": [{"alg": cyclonedx_alg, "content": digest}],
        }, rel)
        count += 1
    if count == 0:
        raise ValueError(f"{rel}: no locked npm packages")
    return count


def python_components(path: Path, rel: str, components: dict) -> int:
    entries = parse_hashed_lock(path)  # fail-closed: pinned + hashed only
    for entry in entries:
        ref = _purl("pypi", entry.normalized_name, entry.version)
        props = [{"name": "osiris:hash-meaning",
                  "value": "each digest is one locked distribution artifact; bytes not re-fetched"}]
        if entry.marker:
            props.append({"name": "osiris:environment-marker", "value": entry.marker})
        _merge(components, {
            "type": "library", "bom-ref": ref, "name": entry.normalized_name,
            "version": entry.version, "scope": "required", "purl": ref,
            "hashes": [{"alg": "SHA-256", "content": d} for d in entry.hashes],
            "properties": props,
        }, rel)
    return len(entries)


def build_release_sbom(root: Path, source_date_epoch: int | None = None) -> dict:
    found = discover_locks(root)
    missing = sorted(set(EXPECTED_LOCKS) - set(found))
    unexpected = sorted(set(found) - set(EXPECTED_LOCKS))
    if missing:
        raise ValueError(f"expected lockfile(s) missing: {', '.join(missing)}")
    if unexpected:
        raise ValueError(
            "unexpected lockfile(s) not in EXPECTED_LOCKS (update the script, "
            f"do not silently omit): {', '.join(unexpected)}")
    components: dict = {}
    lock_records = []
    for rel in EXPECTED_LOCKS:
        path = root / rel
        if rel.endswith("Cargo.lock"):
            count = cargo_components(path, rel, components)
        elif rel.endswith("package-lock.json"):
            count = npm_components(path, rel, components)
        else:
            count = python_components(path, rel, components)
        lock_records.append({"path": rel, "sha256": sha256_file(path),
                             "locked_entries": count})
    unresolved = unresolved_manifests(root)
    serial_material = "\n".join(f"{r['path']}:{r['sha256']}" for r in lock_records)
    metadata: dict = {
        "tools": [{"vendor": "osiris-eye", "name": "generate_release_sbom.py",
                   "version": "1"}],
        "component": {
            "type": "application", "bom-ref": "osiris-eye", "name": "osiris-eye",
            "properties": [
                {"name": "osiris:paper-only", "value": "true"},
                {"name": "osiris:live_trading_authorized", "value": "false"},
            ],
        },
        "properties": [
            {"name": "osiris:completeness", "value": COMPLETENESS},
            {"name": "osiris:live_trading_authorized", "value": "false"},
            {"name": "osiris:lockfiles", "value": json.dumps(lock_records, sort_keys=True)},
            {"name": "osiris:unresolved-manifests",
             "value": " ".join(unresolved) if unresolved else "none"},
        ],
    }
    if source_date_epoch is not None:
        metadata["timestamp"] = datetime.fromtimestamp(
            source_date_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "bomFormat": "CycloneDX", "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, serial_material)}",
        "version": 1, "metadata": metadata,
        "components": [components[k] for k in sorted(components)],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, help="output path (default: stdout)")
    parser.add_argument("--source-date-epoch", type=int,
                        default=int(os.environ["SOURCE_DATE_EPOCH"])
                        if os.environ.get("SOURCE_DATE_EPOCH", "").isdigit() else None)
    args = parser.parse_args(argv)
    try:
        sbom = build_release_sbom(args.root.resolve(), args.source_date_epoch)
    except (ValueError, OSError, json.JSONDecodeError, tomllib.TOMLDecodeError) as err:
        print(f"release SBOM: FAIL: {err}", file=sys.stderr)
        return 1
    text = json.dumps(sbom, indent=2, sort_keys=True) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        print(f"release SBOM: {len(sbom['components'])} components -> {args.out}")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
