#!/usr/bin/env python3
"""Fail closed when any workflow uses a mutable third-party action reference.

Stdlib-only (the ratchet workflow installs no packages), so this is a
hardened textual scan rather than a YAML parse. It covers workflow files
*and* local composite actions under ``.github/actions/`` -- a local
``uses: ./.github/actions/x`` must not smuggle in an unpinned remote action
or container image that no checker ever sees. ``container:``/``services:``
images must be digest-pinned, escaped YAML keys (``"us\\u0065s":``) that a
textual scan cannot see are rejected outright, and local references may
not carry a mutable ``@ref`` or escape the repository with ``../``.
"""
from pathlib import Path
import re
import sys

USE = re.compile(r"(?:^|[\s{\[,])['\"]?uses['\"]?\s*:\s*['\"]?([^\s#'\",}\]]+)", re.MULTILINE)
IMAGE = re.compile(r"(?:^|[\s{\[,])['\"]?(?:image|container)['\"]?\s*:\s*['\"]?([^\s#'\",}\]]+)", re.MULTILINE)
ESCAPED_KEY = re.compile(r"""['"][^'"\n]*\\u[0-9a-fA-F]{4}[^'"\n]*['"]\s*:""")
SHA = re.compile(r"^[0-9a-fA-F]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-fA-F]{64}$")


def _reference_error(action: str) -> str | None:
    if action.startswith("./"):
        if "@" in action:
            return f"local action must not carry a ref: {action}"
        if ".." in Path(action).parts:
            return f"local action escapes the repository: {action}"
        return None
    if action.startswith("../") or action.startswith("/"):
        return f"action reference escapes the repository: {action}"
    if action.startswith("docker://"):
        ref = action[len("docker://"):]
        if "@" not in ref or not DIGEST.fullmatch(ref.rsplit("@", 1)[-1]):
            return f"unpinned docker action {action}"
        return None
    if action.count("@") != 1 or not SHA.fullmatch(action.rsplit("@", 1)[-1]):
        return f"unpinned action {action}"
    return None


def _image_error(image: str) -> str | None:
    # A composite Docker action may build a local Dockerfile instead.
    if image.startswith("./") or image == "Dockerfile" or image.endswith("/Dockerfile"):
        if ".." in Path(image).parts:
            return f"container image escapes the repository: {image}"
        return None
    if "@" not in image or not DIGEST.fullmatch(image.rsplit("@", 1)[-1]):
        return f"unpinned container image {image}"
    return None


def _scan_file(root: Path, path: Path) -> list[str]:
    errors = []
    text = path.read_text(encoding="utf-8")
    label = path.relative_to(root)
    if ESCAPED_KEY.search(text):
        errors.append(f"{label}: escaped YAML key cannot be audited textually")
    for action in USE.findall(text):
        if error := _reference_error(action):
            errors.append(f"{label}: {error}")
    for image in IMAGE.findall(text):
        if image.startswith(("{", "[")):
            continue  # container: {image: ...} is caught by the image key
        if error := _image_error(image):
            errors.append(f"{label}: {error}")
    return errors


def violations(root: Path) -> list[str]:
    root = Path(root)
    workflows = root / ".github" / "workflows"
    files = sorted(workflows.glob("*.yml")) + sorted(workflows.glob("*.yaml"))
    if not files:
        # Scanning nothing is not a pass.
        return ["no workflow YAML files found"]
    actions = root / ".github" / "actions"
    if actions.is_dir():
        files += sorted(actions.rglob("action.yml")) + sorted(actions.rglob("action.yaml"))
    errors = []
    for path in files:
        errors.extend(_scan_file(root, path))
    return errors


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    errors = violations(root)
    for error in errors:
        print(error, file=sys.stderr)
    print(f"Action pin ratchet: {'FAIL' if errors else 'PASS'}")
    raise SystemExit(bool(errors))
