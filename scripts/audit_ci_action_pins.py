#!/usr/bin/env python3
"""Offline inventory of GitHub Actions references; no network calls."""
from __future__ import annotations
import argparse
import json
import re
from pathlib import Path

USES = re.compile(r"(?:^|[\s{\[,])['\"]?uses['\"]?\s*:\s*['\"]?([^\s#'\",}\]]+)", re.MULTILINE)
IMAGE = re.compile(r"(?:^|[\s{\[,])['\"]?(?:image|container)['\"]?\s*:\s*['\"]?([^\s#'\",}\]]+)", re.MULTILINE)
SHA = re.compile(r"^[0-9a-fA-F]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-fA-F]{64}$")


def classify(ref: str) -> str:
    if ref.startswith("./"):
        return "local"
    if ref.startswith("docker://"):
        return "pinned" if "@"+ "sha256:" in ref and DIGEST.fullmatch(ref.rsplit("@", 1)[1]) else "mutable"
    if "@" not in ref:
        return "invalid"
    revision = ref.rsplit("@", 1)[1]
    if DIGEST.fullmatch(revision):
        return "pinned"
    return "pinned" if SHA.fullmatch(revision) else "mutable"


def audit(root: Path) -> dict:
    root = Path(root)
    files = sorted(root.glob("*.yml")) + sorted(root.glob("*.yaml"))
    # Local composite actions beside the workflows directory are part of
    # the same supply chain; a local uses: must not hide a mutable ref.
    actions = root.parent / "actions"
    if actions.is_dir():
        files += sorted(actions.rglob("action.yml")) + sorted(actions.rglob("action.yaml"))
    if not files:
        # Auditing nothing is not a pass, strict or otherwise.
        raise ValueError(f"no workflow YAML files found in {root}")
    records = []
    for path in files:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            # Intentionally only static uses/image values; expressions are
            # rejected by classify(). Every match on the line is recorded:
            # flow-style steps can carry several references on one line.
            for match in list(USES.finditer(line)) + list(IMAGE.finditer(line)):
                ref = match.group(1)
                if ref.startswith(("{", "[")):
                    continue
                if ref.startswith("${{"):
                    status = "invalid"
                else:
                    status = classify(ref)
                records.append({"file": path.name, "line": number, "reference": ref, "status": status})
    return {"schema": "osiris.ci_action_pinning_audit.v1", "references": records,
            "counts": {status: sum(x["status"] == status for x in records)
                       for status in ("pinned", "mutable", "invalid", "local")}}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workflow-dir", type=Path, default=Path(".github/workflows"))
    parser.add_argument("--strict", action="store_true", help="fail if any mutable or invalid reference remains")
    args = parser.parse_args()
    if not args.workflow_dir.is_dir():
        parser.error("workflow directory does not exist")
    try:
        report = audit(args.workflow_dir)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(args.strict and (report["counts"]["mutable"] or report["counts"]["invalid"]))


if __name__ == "__main__":
    raise SystemExit(main())
