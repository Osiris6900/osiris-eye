#!/usr/bin/env python3
"""Generate a deterministic CycloneDX SBOM for locked Rust, npm, and Python packages.

Exact-version crate license metadata is fetched from crates.io unless present in
an offline cache. When the hashed Python deployment lock is supplied, each pin
becomes a PyPI component carrying the lock's sha256 artifact digests and the
checked-in license expression. Those digests are copied from the lock; the
artifact bytes are not downloaded again. Without the lock, Python stays an
explicitly unresolved application.
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tomllib
from urllib.parse import quote
from urllib.request import Request, urlopen
import uuid

from check_license_provenance import best_expression
from python_lock import LOCK_RELATIVE_PATH, parse_hashed_lock

CARGO_REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
CACHE_SCHEMA = "osiris.crate-license-cache.v1"
PYPI_LICENSE_SCHEMA = "osiris.python-license-provenance.v1"
USER_AGENT = "osiris-eye-dependency-sbom (https://github.com/Osiris6900/osiris-eye)"
# Locked/manifest roots this SBOM does NOT cover. Declared in the SBOM
# itself so a consumer never mistakes it for a complete inventory:
# the fuzz graph is advisory-scanned but its 52 fuzz-only crates have
# no license-cache entries yet, and angel-desktop has no Cargo.lock
# at all (held eframe slice). Remove an entry only by actually
# including that root's locked graph.
KNOWN_EXCLUDED_ROOTS = (
    "services/p2p-node/fuzz/Cargo.lock",
    "apps/angel-desktop/Cargo.toml (no Cargo.lock)",
)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def empty_cache() -> dict:
    return {"schema": CACHE_SCHEMA, "crates": {}}


def load_cache(path: Path) -> dict:
    if not path.exists():
        return empty_cache()
    document = json.loads(path.read_text())
    if not isinstance(document, dict) or document.get("schema") != CACHE_SCHEMA:
        raise ValueError(f"{path}: unsupported crate metadata cache")
    if not isinstance(document.get("crates"), dict):
        raise ValueError(f"{path}: crates must be a mapping")
    return document


def cargo_packages(path: Path) -> tuple[list[dict], list[dict]]:
    document = tomllib.loads(path.read_text())
    packages = document.get("package")
    if not isinstance(packages, list):
        raise ValueError(f"{path}: Cargo lockfile must contain package entries")
    local, registry = [], []
    for package in packages:
        name, version = package.get("name"), package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError(f"{path}: every package needs text name/version")
        source = package.get("source")
        if source is None:
            local.append(package)
            continue
        if source != CARGO_REGISTRY:
            raise ValueError(f"{path}: unsupported Cargo source for {name}@{version}: {source}")
        checksum = package.get("checksum")
        if not isinstance(checksum, str) or len(checksum) != 64:
            raise ValueError(f"{path}: missing SHA-256 checksum for {name}@{version}")
        try:
            bytes.fromhex(checksum)
        except ValueError as error:
            raise ValueError(f"{path}: invalid checksum for {name}@{version}") from error
        registry.append(package)
    return local, registry


def fetch_crate(name: str, version: str) -> dict:
    url = f"https://crates.io/api/v1/crates/{quote(name, safe='')}/{quote(version, safe='')}"
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=30) as response:
        document = json.load(response)
    metadata = document.get("version") if isinstance(document, dict) else None
    if not isinstance(metadata, dict):
        raise ValueError(f"crates.io returned no version metadata for {name}@{version}")
    if metadata.get("crate") != name or metadata.get("num") != version:
        raise ValueError(f"crates.io returned mismatched metadata for {name}@{version}")
    return {
        "license": metadata.get("license"),
        "license_file": metadata.get("license_file"),
        "checksum": metadata.get("checksum"),
        "source": url,
    }


def resolve_crate_metadata(packages: list[dict], cache: dict, offline: bool) -> dict[str, dict]:
    cached = cache["crates"]
    missing = [p for p in packages if f"{p['name']}@{p['version']}" not in cached]
    if offline and missing:
        names = ", ".join(f"{p['name']}@{p['version']}" for p in missing[:10])
        raise ValueError(f"offline crate cache is missing {len(missing)} package(s): {names}")
    if missing:
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = {
                executor.submit(fetch_crate, p["name"], p["version"]): p for p in missing
            }
            for future, package in futures.items():
                key = f"{package['name']}@{package['version']}"
                try:
                    cached[key] = future.result()
                except Exception as error:
                    raise ValueError(f"could not retrieve {key}: {error}") from error

    resolved = {}
    for package in packages:
        key = f"{package['name']}@{package['version']}"
        metadata = cached[key]
        if metadata.get("checksum") != package["checksum"]:
            raise ValueError(f"crate checksum mismatch for {key}")
        has_license = isinstance(metadata.get("license"), str) and metadata["license"].strip()
        has_license_file = (
            isinstance(metadata.get("license_file"), str) and metadata["license_file"].strip()
        )
        if not has_license and not has_license_file:
            raise ValueError(f"crate license metadata missing for {key}")
        resolved[key] = metadata
    return resolved


def license_field(metadata: dict) -> list[dict]:
    if isinstance(metadata.get("license"), str) and metadata["license"].strip():
        return [{"expression": metadata["license"]}]
    return [{"license": {"name": f"SEE LICENSE IN {metadata['license_file']}"}}]


def purl(ecosystem: str, name: str, version: str | None = None) -> str:
    if ecosystem == "npm" and name.startswith("@"):
        scope, separator, package = name.partition("/")
        if not separator or not package:
            raise ValueError(f"invalid scoped npm package: {name}")
        value = f"pkg:npm/{quote(scope, safe='')}/{quote(package, safe='')}"
    else:
        value = f"pkg:{ecosystem}/{quote(name, safe='')}"
    return value if version is None else f"{value}@{quote(version, safe='')}"


def npm_hash(integrity: str) -> dict:
    candidates = {}
    for token in integrity.split():
        algorithm, separator, encoded = token.partition("-")
        if not separator or algorithm not in ("sha512", "sha256", "sha1"):
            continue
        try:
            decoded = base64.b64decode(encoded, validate=True).hex()
        except ValueError as error:
            raise ValueError("invalid npm integrity base64") from error
        candidates[algorithm] = decoded
    for algorithm, cyclonedx_name in (("sha512", "SHA-512"), ("sha256", "SHA-256"), ("sha1", "SHA-1")):
        if algorithm in candidates:
            return {"alg": cyclonedx_name, "content": candidates[algorithm]}
    raise ValueError("npm package needs a supported SHA-512/SHA-256/SHA-1 integrity hash")


def _strict_json(text: str, path: Path):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{path}: duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError(f"{path}: non-finite JSON constant: {value}")

    return json.loads(
        text, object_pairs_hook=unique_object, parse_constant=invalid_constant
    )


def npm_packages(path: Path) -> tuple[dict, list[dict]]:
    document = _strict_json(path.read_text(), path)
    if document.get("lockfileVersion") != 3 or not isinstance(document.get("packages"), dict):
        raise ValueError(f"{path}: expected npm lockfileVersion 3 with packages")
    packages = document["packages"]
    root = packages.get("")
    if not isinstance(root, dict):
        raise ValueError(f"{path}: missing root package")
    resolved = []
    seen = set()
    for package_path, package in packages.items():
        if not package_path:
            continue
        name = package.get("name") or package_path.rsplit("node_modules/", 1)[-1]
        version = package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError(f"{path}: invalid package at {package_path}")
        if (name, version) in seen:
            raise ValueError(f"{path}: duplicate npm identity {name}@{version}; deduplication review required")
        seen.add((name, version))
        license_name = package.get("license")
        if not isinstance(license_name, str) or not license_name.strip():
            raise ValueError(f"{path}: license missing for {name}@{version}")
        # Name/version alone do not bind the tarball npm ci installs: a
        # lock entry repointed at another registry (with a matching
        # integrity hash for malicious bytes) would otherwise be scanned
        # and inventoried as the clean registry package.
        resolved_url = package.get("resolved")
        if not isinstance(resolved_url, str) or not resolved_url.startswith(
            "https://registry.npmjs.org/"
        ):
            raise ValueError(
                f"{path}: {name}@{version} is not resolved from registry.npmjs.org"
            )
        integrity = package.get("integrity")
        if not isinstance(integrity, str) or not integrity.startswith(
            ("sha512-", "sha256-")
        ):
            raise ValueError(f"{path}: {name}@{version} lacks a strong integrity hash")
        resolved.append((package_path, name, version, package))
    return root, resolved


def application(
    ecosystem: str, name: str, version: str | None, properties: list[dict] | None = None
) -> dict:
    reference = purl(ecosystem, name, version)
    component = {
        "type": "application",
        "bom-ref": reference,
        "name": name,
        "purl": reference,
        "properties": properties or [],
    }
    if version is not None:
        component["version"] = version
    return component


def pypi_license_map(evidence_path: Path, lock_path: Path) -> dict[tuple[str, str], str]:
    """Return (normalized name, version) -> SPDX expression for the lock."""
    document = json.loads(evidence_path.read_text())
    if not isinstance(document, dict) or document.get("schema") != PYPI_LICENSE_SCHEMA:
        raise ValueError(f"{evidence_path}: unsupported Python license evidence")
    recorded = document.get("lock", {}).get("sha256") if isinstance(document.get("lock"), dict) else None
    if recorded != sha256_file(lock_path):
        raise ValueError(f"{evidence_path}: license evidence does not match {lock_path}")
    packages = document.get("packages")
    if not isinstance(packages, list):
        raise ValueError(f"{evidence_path}: packages must be a list")
    found: dict[tuple[str, str], str] = {}
    for record in packages:
        if not isinstance(record, dict):
            raise ValueError(f"{evidence_path}: license evidence record is not an object")
        name, version = record.get("normalized_name"), record.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError(f"{evidence_path}: license evidence record is missing name or version")
        expression = record.get("resolved_expression")
        if not isinstance(expression, str) or not expression.strip():
            expression = best_expression(record)
        if not isinstance(expression, str) or not expression.strip():
            raise ValueError(f"{evidence_path}: license expression missing for {name}=={version}")
        key = (name, version)
        if key in found:
            raise ValueError(f"{evidence_path}: duplicate license evidence for {name}=={version}")
        found[key] = expression.strip()
    return found


def pypi_component(entry, expression: str) -> dict:
    reference = purl("pypi", entry.normalized_name, entry.version)
    properties = [
        {"name": "osiris:hash-source", "value": LOCK_RELATIVE_PATH},
        {
            "name": "osiris:artifact-sha256",
            "value": " ".join(entry.hashes),
        },
        {
            "name": "osiris:hash-meaning",
            "value": "each digest is one locked distribution artifact; bytes were not re-fetched",
        },
    ]
    if entry.marker:
        properties.append({"name": "osiris:environment-marker", "value": entry.marker})
    return {
        "type": "library",
        "bom-ref": reference,
        "name": entry.normalized_name,
        "version": entry.version,
        "scope": "required",
        "purl": reference,
        "licenses": [{"expression": expression}],
        "hashes": [{"alg": "SHA-256", "content": digest} for digest in entry.hashes],
        "properties": properties,
        "externalReferences": [{
            "type": "distribution",
            "url": (
                "https://pypi.org/pypi/"
                f"{quote(entry.normalized_name, safe='')}/{quote(entry.version, safe='')}/json"
            ),
        }],
    }


def build_sbom(
    cargo_lock: Path,
    npm_lock: Path,
    pyproject: Path,
    cache: dict,
    offline: bool,
    python_lock: Path | None = None,
    pypi_licenses: dict[tuple[str, str], str] | None = None,
    additional_cargo_locks: dict[str, Path] | None = None,
) -> dict:
    input_files = {
        "apps/web/package-lock.json": npm_lock,
        "services/p2p-node/Cargo.lock": cargo_lock,
        "services/quant-api/pyproject.toml": pyproject,
    }
    if python_lock is not None:
        input_files[LOCK_RELATIVE_PATH] = python_lock
    additional_cargo_locks = dict(additional_cargo_locks or {})
    for relative, path in additional_cargo_locks.items():
        if (not isinstance(relative, str) or not relative.strip() or Path(relative).is_absolute()
                or ".." in Path(relative).parts or relative in input_files
                or relative == LOCK_RELATIVE_PATH):
            raise ValueError("invalid additional Cargo lock identity")
        input_files[relative] = path
    lock_hashes = {relative: sha256_file(path) for relative, path in input_files.items()}
    local_cargo, registry_cargo = cargo_packages(cargo_lock)
    local = {(item["name"], item["version"]): item for item in local_cargo}
    registry = {(item["name"], item["version"]): item for item in registry_cargo}
    for relative, path in sorted(additional_cargo_locks.items()):
        additional_local, additional_registry = cargo_packages(path)
        for item in additional_local:
            local[(item["name"], item["version"])] = item
        for item in additional_registry:
            key = (item["name"], item["version"])
            if key in registry and registry[key]["checksum"] != item["checksum"]:
                raise ValueError(f"conflicting Cargo checksum for {key[0]}@{key[1]}")
            registry[key] = item
    local_cargo = [local[key] for key in sorted(local)]
    registry_cargo = [registry[key] for key in sorted(registry)]
    crate_metadata = resolve_crate_metadata(registry_cargo, cache, offline)
    npm_root, locked_npm = npm_packages(npm_lock)
    python_project = tomllib.loads(pyproject.read_text()).get("project", {})
    python_name = python_project.get("name")
    python_version = python_project.get("version")
    if not isinstance(python_name, str) or not isinstance(python_version, str):
        raise ValueError(f"{pyproject}: Python project name/version missing")

    pypi_entries = []
    python_resolution = "unresolved"
    if python_lock is not None:
        if pypi_licenses is None:
            raise ValueError("hashed Python lock requires license evidence for every pin")
        pypi_entries = parse_hashed_lock(python_lock)
        expected = {(entry.normalized_name, entry.version) for entry in pypi_entries}
        extra = sorted(set(pypi_licenses) - expected)
        if extra:
            raise ValueError(f"license evidence is not in the deployment lock: {extra[0][0]}=={extra[0][1]}")
        missing = [entry for entry in pypi_entries if (entry.normalized_name, entry.version) not in pypi_licenses]
        if missing:
            entry = missing[0]
            raise ValueError(f"license evidence missing for {entry.normalized_name}=={entry.version}")
        python_resolution = "hashed-deployment-lock"
    elif pypi_licenses is not None:
        raise ValueError("Python license evidence requires the hashed deployment lock")

    serial_material = "\n".join(f"{key}:{value}" for key, value in sorted(lock_hashes.items()))
    python_properties = [
        {"name": "osiris:dependency-resolution", "value": python_resolution},
        {"name": "osiris:requires-python", "value": python_project.get("requires-python", "")},
        {
            "name": "osiris:declared-dependencies",
            "value": json.dumps(python_project.get("dependencies", []), separators=(",", ":")),
        },
    ]
    if python_lock is not None:
        python_properties.append({"name": "osiris:python-lock", "value": LOCK_RELATIVE_PATH})
        python_properties.append({"name": "osiris:locked-distributions", "value": str(len(pypi_entries))})
    components = []
    for package in local_cargo:
        # Path-sourced Cargo packages have no crates.io source/checksum in
        # the lock. That covers first-party roots and vendored crates (e.g.
        # netlink-packet-core, see services/p2p-node/vendor/); mark them so
        # a vendored third-party crate is never presented as a registry
        # component with registry license/hash evidence it does not have.
        components.append(application(
            "generic", package["name"], package["version"],
            [{"name": "osiris:cargo-source",
              "value": "path (not crates.io registry)"}],
        ))
    components.append(application("npm", npm_root["name"], npm_root["version"]))
    components.append(application("generic", python_name, python_version, python_properties))

    for package in sorted(registry_cargo, key=lambda p: (p["name"], p["version"])):
        key = f"{package['name']}@{package['version']}"
        reference = purl("cargo", package["name"], package["version"])
        components.append({
            "type": "library",
            "bom-ref": reference,
            "name": package["name"],
            "version": package["version"],
            "scope": "required",
            "purl": reference,
            "licenses": license_field(crate_metadata[key]),
            "hashes": [{"alg": "SHA-256", "content": package["checksum"]}],
            "externalReferences": [{
                "type": "distribution",
                "url": f"https://crates.io/api/v1/crates/{quote(package['name'], safe='')}/{quote(package['version'], safe='')}/download",
            }],
        })
    for _, name, version, package in sorted(locked_npm, key=lambda item: (item[1], item[2])):
        reference = purl("npm", name, version)
        components.append({
            "type": "library",
            "bom-ref": reference,
            "name": name,
            "version": version,
            "scope": "optional" if package.get("dev") or package.get("optional") else "required",
            "purl": reference,
            "licenses": [{"expression": package["license"]}],
            "hashes": [npm_hash(package["integrity"])],
            "externalReferences": [{"type": "distribution", "url": package["resolved"]}],
        })
    for entry in pypi_entries:
        expression = pypi_licenses[(entry.normalized_name, entry.version)]
        if not isinstance(expression, str) or not expression.strip():
            raise ValueError(f"license evidence missing for {entry.normalized_name}=={entry.version}")
        components.append(pypi_component(entry, expression.strip()))

    references = [component["bom-ref"] for component in components]
    if len(references) != len(set(references)):
        raise ValueError("duplicate CycloneDX bom-ref detected")
    if any(sha256_file(path) != lock_hashes[relative] for relative, path in input_files.items()):
        raise ValueError("input changed during SBOM generation")
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, serial_material)}",
        "version": 1,
        "metadata": {
            "component": application("generic", "osiris-eye", None, [
                {"name": f"osiris:input-sha256:{key}", "value": value}
                for key, value in sorted(lock_hashes.items())
            ] + [{"name": "osiris:python-deployment-resolution", "value": python_resolution}]
            + [{"name": "osiris:excluded-dependency-root", "value": excluded}
               for excluded in KNOWN_EXCLUDED_ROOTS
               if excluded.split(" ")[0] not in lock_hashes]),
        },
        "components": components,
    }


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--crate-cache", type=Path,
        default=Path.home() / ".cache/osiris-eye/crate-license-cache.json",
    )
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--provenance-output", type=Path,
                        help="Retain unsigned source/input/output digests alongside the SBOM")
    parser.add_argument("--python-lock", type=Path, default=root / LOCK_RELATIVE_PATH)
    parser.add_argument(
        "--license-evidence",
        type=Path,
        default=root / "docs/PYTHON_LICENSE_PROVENANCE.json",
    )
    args = parser.parse_args()
    try:
        if not args.python_lock.is_file():
            raise ValueError(f"missing {args.python_lock}; the deployment lock is required")
        cache = load_cache(args.crate_cache)
        sbom = build_sbom(
            root / "services/p2p-node/Cargo.lock",
            root / "apps/web/package-lock.json",
            root / "services/quant-api/pyproject.toml",
            cache,
            args.offline,
            args.python_lock,
            pypi_license_map(args.license_evidence, args.python_lock),
            additional_cargo_locks={
                "crates/native-feed/Cargo.lock": root / "crates/native-feed/Cargo.lock",
                "crates/risk-kernel/Cargo.lock": root / "crates/risk-kernel/Cargo.lock",
            },
        )
        serialized = json.dumps(sbom, indent=2, sort_keys=True) + "\n"
        provenance = None
        if args.provenance_output:
            def git_value(*arguments):
                return subprocess.check_output(["git", *arguments], cwd=root, text=True).strip()

            checkout = git_value("rev-parse", "HEAD")
            candidate = os.getenv("OSIRIS_CANDIDATE_HEAD", checkout)
            if len(candidate) != 40 or any(char not in "0123456789abcdef" for char in candidate):
                raise ValueError("full lowercase candidate SHA required")
            properties = sbom["metadata"]["component"]["properties"]
            provenance = {
                "schema": "osiris.dependency-sbom-provenance.v1",
                "candidate_commit": candidate, "checkout_commit": checkout,
                "checkout_tree": git_value("rev-parse", "HEAD^{tree}"),
                "checkout_dirty": bool(git_value("status", "--porcelain")),
                "generator_sha256": sha256_file(Path(__file__)),
                "crate_license_metadata_sha256": hashlib.sha256(
                    (json.dumps(cache, indent=2, sort_keys=True) + "\n").encode()
                ).hexdigest(),
                "python_license_evidence_sha256": sha256_file(args.license_evidence),
                "input_sha256": {item["name"].removeprefix("osiris:input-sha256:"): item["value"]
                                  for item in properties if item["name"].startswith("osiris:input-sha256:")},
                "sbom_sha256": hashlib.sha256(serialized.encode()).hexdigest(),
                "component_count": len(sbom["components"]),
                "ci_run_id": os.getenv("GITHUB_RUN_ID"),
                "ci_run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
                "signature_verified": False, "licences_independently_reviewed": False,
                "release_gate_accepted": False, "live_trading_authorized": False,
            }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized)
        if provenance is not None:
            args.provenance_output.parent.mkdir(parents=True, exist_ok=True)
            args.provenance_output.write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n")
            args.output.with_suffix(args.output.suffix + ".sha256").write_text(
                provenance["sbom_sha256"] + "  " + args.output.name + "\n")
        if not args.offline:
            args.crate_cache.parent.mkdir(parents=True, exist_ok=True)
            args.crate_cache.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        raise SystemExit(str(error)) from error
    pypi_count = sum(component["purl"].startswith("pkg:pypi/") for component in sbom["components"])
    print(
        f"Wrote {args.output} with {len(sbom['components'])} components, "
        f"including {pypi_count} hashed Python deployment distributions"
    )


if __name__ == "__main__":
    main()
