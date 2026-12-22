"""Dependency lockfile inventory gate; not a vulnerability scan.

Every lockfile that feeds a build must be present and non-empty -- an
inventory that only names some roots lets a deleted or emptied lock for
another root pass unnoticed -- and the npm lock must contain an actual
package graph (root entry plus resolved, integrity-pinned packages), not
merely a version number and an empty ``packages`` mapping.

The gate also fails closed on lockfiles it does not know about: a new
``Cargo.lock``/``package-lock.json`` (e.g. for the currently unlocked
a new desktop manifest) must be added here, to the advisory
scan, and to the SBOM before it can land, instead of silently shipping
an uninventoried dependency graph. Registry Cargo packages must carry
a SHA-256 checksum (path packages legitimately have none), npm
packages must carry an https ``resolved`` URL and an ``integrity``
digest, the npm lock root must match ``package.json``, and every
Python deployment pin must be ``name==version`` with a sha256 hash.
"""
import argparse
import json
import re
from pathlib import Path
import tomllib

REQUIRED = (
    "apps/angel-desktop/Cargo.lock",
    "services/p2p-node/Cargo.lock",
    "services/p2p-node/fuzz/Cargo.lock",
    "crates/native-feed/Cargo.lock",
    "crates/risk-kernel/Cargo.lock",
    "apps/web/package-lock.json",
    "apps/web/package.json",
    "services/quant-api/pyproject.toml",
    "services/quant-api/requirements-lock.txt",
)

CARGO_LOCKS = tuple(name for name in REQUIRED if name.endswith("Cargo.lock"))

LOCK_FILENAMES = {"Cargo.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"}
SKIP_DIRS = {".git", "target", "node_modules", "__pycache__", ".venv"}
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
PYTHON_PIN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[^\]]+\])?==[^\s;]+"
    r"(\s+--hash=sha256:[0-9a-f]{64})+\s*$"
)


def _discovered_locks(root):
    found = []
    for path in root.rglob("*"):
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        if path.is_file() and path.name in LOCK_FILENAMES:
            found.append(path.relative_to(root).as_posix())
    return sorted(found)


def validate(root):
    root = Path(root)
    errors = []
    for relative in REQUIRED:
        path = root / relative
        if not path.is_file() or path.stat().st_size == 0:
            errors.append(f"missing or empty dependency input: {relative}")
    if root.is_dir():
        for relative in _discovered_locks(root):
            if relative not in REQUIRED:
                errors.append(
                    f"lockfile not in dependency inventory "
                    f"(add to inventory, advisory scan and SBOM): {relative}"
                )
    for relative in CARGO_LOCKS:
        path = root / relative
        if not path.is_file():
            continue
        try:
            document = tomllib.loads(path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError):
            errors.append(f"invalid Cargo lockfile TOML: {relative}")
            continue
        packages = document.get("package")
        if not isinstance(packages, list) or not packages:
            errors.append(f"Cargo lockfile has no package entries: {relative}")
            continue
        for package in packages:
            if not isinstance(package, dict) or not isinstance(
                package.get("name"), str
            ) or not isinstance(package.get("version"), str):
                errors.append(f"Cargo lockfile package lacks name/version: {relative}")
                break
            # Registry packages are integrity-pinned by checksum; path
            # packages (no source) and git packages (pinned by the
            # revision in their source) legitimately omit it.
            if str(package.get("source", "")).startswith(
                "registry+"
            ) and not SHA256_HEX.fullmatch(
                str(package.get("checksum", ""))
            ):
                errors.append(
                    f"Cargo registry package lacks sha256 checksum: "
                    f"{relative}:{package.get('name')}"
                )
                break
    pyproject = root / "services/quant-api/pyproject.toml"
    if pyproject.is_file():
        try:
            project = tomllib.loads(
                pyproject.read_text(encoding="utf-8")
            ).get("project", {})
            if not isinstance(project.get("name"), str) or not isinstance(
                project.get("version"), str
            ):
                errors.append("pyproject.toml lacks project name/version")
        except (ValueError, UnicodeError):
            errors.append("invalid pyproject.toml")
    python_lock = root / "services/quant-api/requirements-lock.txt"
    if python_lock.is_file():
        logical, buffer = [], ""
        for line in python_lock.read_text(encoding="utf-8").splitlines():
            stripped = line.rstrip()
            if stripped.endswith("\\"):
                buffer += stripped[:-1] + " "
            else:
                logical.append(buffer + line)
                buffer = ""
        pins = [
            line.strip()
            for line in logical
            if line.strip() and not line.strip().startswith("#")
        ]
        if not pins or any(not PYTHON_PIN.match(pin) for pin in pins):
            errors.append(
                "requirements-lock.txt pins must be name==version with sha256 hashes"
            )
    package_json = {}
    manifest = root / "apps/web/package.json"
    if manifest.is_file():
        try:
            package_json = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(package_json, dict) or not isinstance(
                package_json.get("name"), str
            ) or not isinstance(package_json.get("version"), str):
                errors.append("package.json lacks name/version")
                package_json = {}
        except (ValueError, UnicodeError):
            errors.append("invalid package.json JSON")
    lock = root / "apps/web/package-lock.json"
    if lock.is_file():
        try:
            data = json.loads(lock.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError):
            errors.append("invalid npm lockfile JSON")
            data = None
        if data is not None:
            packages = data.get("packages") if isinstance(data, dict) else None
            if (
                not isinstance(data, dict)
                or type(data.get("lockfileVersion")) is not int
                or data.get("lockfileVersion") not in (2, 3)
                or not isinstance(packages, dict)
                or not isinstance(packages.get(""), dict)
                or len(packages) < 2
            ):
                errors.append("npm lockfile must contain versioned package graph")
            else:
                root_entry = packages[""]
                if package_json and (
                    root_entry.get("name") != package_json.get("name")
                    or root_entry.get("version") != package_json.get("version")
                    or data.get("name") != package_json.get("name")
                    or data.get("version") != package_json.get("version")
                ):
                    errors.append("npm lockfile root does not match package.json")
                for package_path, package in packages.items():
                    if not package_path:
                        continue
                    if not isinstance(package, dict) or not isinstance(
                        package.get("version"), str
                    ):
                        errors.append(
                            f"npm lockfile package lacks a version: {package_path}"
                        )
                        break
                    # Workspace/link entries resolve locally; everything
                    # else must be fetched over https with an integrity
                    # digest, as the docstring has always promised.
                    if package.get("link"):
                        continue
                    resolved = package.get("resolved")
                    integrity = package.get("integrity")
                    if not isinstance(resolved, str) or not resolved.startswith(
                        "https://"
                    ):
                        errors.append(
                            f"npm lockfile package lacks https resolved URL: "
                            f"{package_path}"
                        )
                        break
                    if not isinstance(integrity, str) or not re.fullmatch(
                        r"sha(1|256|384|512)-[A-Za-z0-9+/=]+", integrity
                    ):
                        errors.append(
                            f"npm lockfile package lacks integrity digest: "
                            f"{package_path}"
                        )
                        break
    return errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    args = parser.parse_args()
    problems = validate(args.root)
    print(json.dumps({"passed": not problems, "errors": problems}))
    raise SystemExit(bool(problems))
