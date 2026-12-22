#!/usr/bin/env python3
"""Fail-closed guard for the draft-release pipeline (docs/RELEASE_PIPELINE.md).

Checks the pushable pieces always (scripts + doc exist, paper-only stamps)
and the safety invariants of .github/workflows/release-pipeline.yml, which
is landed in-tree: workflow_dispatch ONLY (no push/tag/schedule
auto-publish), every action pinned to a full SHA, least-privilege
permissions (contents:write only in the release job, id-token:write only
in the attest job), draft release only, no tag creation. Absence of the
workflow is reported, and --require-workflow makes it fail. The doc must
not claim the workflow still ships as a patch / awaits landing, and its
Cargo.lock count must match the tree (stale-fact guard). Landed is not
dispatched: this checker signs nothing, dispatches nothing, and promotes
no gate.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/release-pipeline.yml"
REQUIRED_FILES = (
    "scripts/generate_release_sbom.py",
    "scripts/reproducible_release_build.py",
    "docs/RELEASE_PIPELINE.md",
)
SHA_PIN = re.compile(r"uses:\s*([^\s#]+)@([0-9a-f]{40})\b")
ANY_USES = re.compile(r"uses:\s*([^\s#]+)")


def workflow_problems(text: str) -> list[str]:
    # Comments explain the rules; they must not trip them.
    text = "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith("#"))
    problems = []
    # Trigger: workflow_dispatch only.
    on_block = re.search(r"^on:\n((?:[ ].*\n)+)", text, re.MULTILINE)
    if not on_block or "workflow_dispatch:" not in on_block.group(1):
        problems.append("workflow must trigger on workflow_dispatch")
    elif re.search(r"^\s+(push|pull_request|schedule|release|create):",
                   on_block.group(1), re.MULTILINE):
        problems.append("workflow must NOT auto-trigger (push/tag/schedule/release)")
    # Every action pinned to a full commit SHA.
    pinned = {m.group(0) for m in SHA_PIN.finditer(text)}
    for m in ANY_USES.finditer(text):
        if m.group(0) not in pinned and not m.group(1).startswith("./"):
            problems.append(f"unpinned action: {m.group(1)}")
    if "actions/attest-build-provenance@" not in text:
        problems.append("provenance attestation step missing")
    # Least privilege: top-level read-only; write scopes confined per job.
    if not re.search(r"^permissions:\n\s+contents: read\s*$", text, re.MULTILINE):
        problems.append("top-level permissions must be exactly contents: read")
    jobs = re.split(r"^  (?=[a-z][a-z0-9_-]*:\s*$)", text, flags=re.MULTILINE)[1:]
    for job in jobs:
        name = job.split(":", 1)[0]
        if "contents: write" in job and name != "release":
            problems.append(f"contents: write outside release job (in {name})")
        if "id-token: write" in job and name != "attest":
            problems.append(f"id-token: write outside attest job (in {name})")
        if "attestations: write" in job and name != "attest":
            problems.append(f"attestations: write outside attest job (in {name})")
        if re.search(r"permissions:\s*write-all", job):
            problems.append(f"write-all permissions in {name}")
    # Draft only; never create/push a tag automatically.
    if "--draft" not in text:
        problems.append("release creation must use --draft")
    if re.search(r"git\s+(tag|push)\b", text):
        problems.append("workflow must not create or push git tags")
    if re.search(r"gh release (create|edit)[^\n]*--draft=false", text):
        problems.append("workflow must not publish (undraft) a release")
    if "live_trading_authorized" not in text:
        problems.append("workflow must stamp/assert live_trading_authorized=false")
    return problems


STALE_DOC_CLAIMS = (
    "Ships as a patch",
    "land the workflow",
    "once landed",
    "not landed yet",
)


def doc_problems(text: str, workflow_present: bool, cargo_lock_count: int) -> list[str]:
    """Reject stale release-pack facts in RELEASE_PIPELINE.md.

    Once the workflow is in-tree, prose claiming it still ships as a patch
    or awaits a human landing step is false and must fail, as must a
    Cargo.lock count that no longer matches the tree.
    """
    problems = []
    if workflow_present:
        for claim in STALE_DOC_CLAIMS:
            if claim in text:
                problems.append(
                    f"docs/RELEASE_PIPELINE.md stale claim {claim!r}: "
                    "the workflow is landed in-tree")
        if "Landed in-tree" not in text:
            problems.append(
                "docs/RELEASE_PIPELINE.md must state the workflow is "
                "Landed in-tree")
    expected = f"{cargo_lock_count}\u00d7 `Cargo.lock`"
    if expected not in text:
        problems.append(
            f"docs/RELEASE_PIPELINE.md must state {expected} "
            f"(tree has {cargo_lock_count} Cargo.lock files)")
    return problems


def check(root: Path, require_workflow: bool) -> list[str]:
    problems = []
    for rel in REQUIRED_FILES:
        if not (root / rel).is_file():
            problems.append(f"missing required file: {rel}")
    doc = root / "docs/RELEASE_PIPELINE.md"
    if doc.is_file():
        text = doc.read_text(encoding="utf-8")
        for needle in ("live_trading_authorized=false", "gh attestation verify",
                       "cosign verify", "draft"):
            if needle not in text:
                problems.append(f"docs/RELEASE_PIPELINE.md missing: {needle}")
    workflow = root / WORKFLOW
    if doc.is_file():
        cargo_locks = [q for q in root.rglob("Cargo.lock")
                       if not {".git", "target", "node_modules"}
                       & set(q.relative_to(root).parts)]
        problems += doc_problems(doc.read_text(encoding="utf-8"),
                                 workflow.is_file(), len(cargo_locks))
    if workflow.is_file():
        problems += [f"{WORKFLOW}: {p}"
                     for p in workflow_problems(workflow.read_text(encoding="utf-8"))]
    elif require_workflow:
        problems.append(f"{WORKFLOW} missing (--require-workflow)")
    else:
        print(f"note: {WORKFLOW} missing from this tree "
              "(see docs/RELEASE_PIPELINE.md)")
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--require-workflow", action="store_true")
    args = parser.parse_args(argv)
    problems = check(args.root.resolve(), args.require_workflow)
    for problem in problems:
        print(f"release pipeline: FAIL: {problem}", file=sys.stderr)
    print(f"release pipeline check: {'FAIL' if problems else 'PASS'}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
