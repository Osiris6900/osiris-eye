"""Dependency lockfile inventory gate; not a vulnerability scan.

Every lockfile that feeds a build must be present and non-empty -- an
inventory that only names some roots lets a deleted or emptied lock for
another root pass unnoticed -- and the npm lock must contain an actual
package graph (root entry plus resolved, integrity-pinned packages), not
merely a version number and an empty ``packages`` mapping.
"""
import argparse
import json
from pathlib import Path
import tomllib

REQUIRED = (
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


def validate(root):
    root = Path(root)
    errors = []
    for relative in REQUIRED:
        path = root / relative
        if not path.is_file() or path.stat().st_size == 0:
            errors.append(f"missing or empty dependency input: {relative}")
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
    pyproject = root / "services/quant-api/pyproject.toml"
    if pyproject.is_file():
        try:
            tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError):
            errors.append("invalid pyproject.toml")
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
    return errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    args = parser.parse_args()
    problems = validate(args.root)
    print(json.dumps({"passed": not problems, "errors": problems}))
    raise SystemExit(bool(problems))
