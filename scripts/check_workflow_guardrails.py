#!/usr/bin/env python3
"""Fail-closed guardrails for GitHub Actions workflows (paper-only repo).

Complements check_action_pins.py / check_action_pinning.py (mutable-ref
ratchet) and check_ci_test_coverage.py (coverage ratchet); it does not
replace them. Rules, all fail-closed (unparseable YAML, unknown permission
scopes, missing files, and empty scans are errors, never passes):

* Every workflow declares explicit top-level ``permissions`` as a mapping.
  ``write-all`` / ``read-all`` strings are rejected anywhere.
* Write scopes are job-scoped only (never top-level) and only in jobs named
  in WRITE_ALLOWLIST below, each with a written justification. Allowlist
  entries are a ratchet: a stale entry (workflow/job/scope gone) fails.
* ``pull_request`` / ``pull_request_target`` workflows never receive write
  scopes, ``secrets.*`` references, ``secrets: inherit``, or
  ``persist-credentials: true`` -- fork PRs must not reach a write token or
  repo secrets. ``pull_request_target`` additionally must not check out the
  PR head ref/sha.
* ``secrets: inherit`` is rejected everywhere; pass named secrets only.
* ``workflow_run`` workflows that use secrets or write scopes must guard
  every such job with an ``if:`` referencing the originating run's
  head repository/branch, so a fork-originated run cannot reach them.
* Action references are pinned to a full 40-hex commit SHA with a version
  comment on the same line (``# v4``). Local composite actions (``./...``)
  are resolved and their inner ``uses:`` / docker image checked the same
  way; ``container:`` / ``services:`` images and ``docker://`` actions must
  be digest-pinned (``@sha256:<64 hex>``). Remote reusable workflows follow
  the same SHA+comment rule.
* ``persist-credentials: true`` only in allowlisted write jobs.

This checker proves static shape only; it does not audit pinned commits.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

# (workflow filename, job id) -> {scope: justification}. Ratchet: stale
# entries fail the check. Adding an entry requires the justification to say
# why the write is needed and why the trigger cannot be reached by a fork.
WRITE_ALLOWLIST: dict[tuple[str, str], dict[str, str]] = {
    ("release-pipeline.yml", "attest"): {
        "id-token": (
            "Keyless cosign signing + GitHub artifact attestation for the "
            "paper-only release bundle. Trigger is workflow_dispatch only "
            "(owner-initiated, no PR/fork path); job runs no repo code, "
            "only downloads the build artifact."
        ),
        "attestations": (
            "Stores the GitHub artifact attestation for the release bundle. "
            "workflow_dispatch only, no PR/fork path, no repo code executed."
        ),
    },
    ("release-pipeline.yml", "release"): {
        "contents": (
            "Creates a DRAFT GitHub release for human review; never "
            "publishes. workflow_dispatch only, no PR/fork path, job runs "
            "no repo code, only downloads the attested artifact."
        ),
    },
}

KNOWN_SCOPES = {
    "actions", "attestations", "checks", "contents", "deployments",
    "discussions", "id-token", "issues", "models", "packages", "pages",
    "pull-requests", "repository-projects", "security-events", "statuses",
}
PR_TRIGGERS = {"pull_request", "pull_request_target"}
SHA = re.compile(r"^[0-9a-fA-F]{40}$")
DIGEST = re.compile(r"@sha256:[0-9a-fA-F]{64}$")
USES_LINE = re.compile(
    r"""(?:^|[\s{\[,])['"]?uses['"]?\s*:\s*['"]?([^\s#'\",}\]]+)['"]?\s*(?:#\s*(\S+))?""",
    re.MULTILINE,
)
SECRET_REF = re.compile(
    r"\$\{\{[^}]*\bsecrets\s*(?:\.\s*([A-Za-z_][A-Za-z0-9_]*)"
    r"|\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\])"
)


class _UniqueKeyLoader(yaml.SafeLoader):
    """Reject duplicate mapping keys rather than silently losing a gate."""


def _unique_mapping(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "workflow mapping", node.start_mark,
                f"duplicate key: {key}", key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping
)


def _triggers(doc: dict) -> set[str]:
    on = doc.get(True, doc.get("on"))  # YAML 1.1 parses bare `on:` as True
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return {str(t) for t in on}
    if isinstance(on, dict):
        return {str(t) for t in on}
    return set()


def _check_permissions_block(perms, where: str, errors: list[str]) -> dict:
    """Validate a permissions value; return {scope: level} ({} if invalid)."""
    if isinstance(perms, str):
        errors.append(
            f"{where}: permissions '{perms}' rejected; declare an explicit "
            "scope mapping (write-all/read-all are never allowed)"
        )
        return {}
    if not isinstance(perms, dict) or not perms:
        errors.append(f"{where}: permissions must be a non-empty scope mapping")
        return {}
    out = {}
    for scope, level in perms.items():
        if scope not in KNOWN_SCOPES:
            errors.append(f"{where}: unknown permission scope '{scope}'")
        elif level not in ("read", "write", "none"):
            errors.append(f"{where}: scope '{scope}' has invalid level '{level}'")
        else:
            out[scope] = level
    return out


def _check_uses_line(action: str, comment: str | None, where: str,
                     errors: list[str]) -> None:
    if action.startswith("./"):
        return  # local composite/reusable: resolved by caller
    if action.startswith("docker://"):
        if not DIGEST.search(action):
            errors.append(f"{where}: docker action not digest-pinned: {action}")
        return
    if action.count("@") != 1 or not SHA.fullmatch(action.rsplit("@", 1)[-1]):
        errors.append(f"{where}: action not pinned to a full commit SHA: {action}")
        return
    if not comment:
        errors.append(
            f"{where}: pinned action lacks a version comment "
            f"(e.g. '# v4'): {action}"
        )


def _check_image(image, where: str, errors: list[str]) -> None:
    if isinstance(image, dict):
        image = image.get("image")
    if not isinstance(image, str) or not DIGEST.search(image):
        errors.append(f"{where}: container/service image not digest-pinned: {image!r}")


def _check_composite(root: Path, rel: str, where: str, errors: list[str],
                     seen: set[Path]) -> None:
    base = (root / rel).resolve()
    action_file = next(
        (base / n for n in ("action.yml", "action.yaml") if (base / n).is_file()),
        None,
    )
    if action_file is None:
        errors.append(f"{where}: local action {rel} has no action.yml/action.yaml")
        return
    if action_file in seen:
        return
    seen.add(action_file)
    text = action_file.read_text(encoding="utf-8")
    try:
        doc = yaml.load(text, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        errors.append(f"{action_file}: unparseable YAML: {exc}")
        return
    if not isinstance(doc, dict):
        errors.append(f"{action_file}: action YAML is not a mapping")
        return
    runs = doc.get("runs") or {}
    if not isinstance(runs, dict):
        errors.append(f"{action_file}: runs is not a mapping")
        return
    if runs.get("using") == "docker":
        _check_image(runs.get("image"), f"{action_file} runs.image", errors)
    for action, comment in USES_LINE.findall(text):
        _check_uses_line(action, comment, str(action_file), errors)
        if action.startswith("./"):
            _check_composite(root, action, str(action_file), errors, seen)


def check_workflow(root: Path, path: Path) -> tuple[list[str], set]:
    """Return (errors, allowlist entries actually exercised)."""
    errors: list[str] = []
    exercised: set = set()
    name = path.name
    text = path.read_text(encoding="utf-8")
    try:
        doc = yaml.load(text, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        return [f"{name}: unparseable YAML: {exc}"], exercised
    if not isinstance(doc, dict):
        return [f"{name}: workflow YAML is not a mapping"], exercised

    triggers = _triggers(doc)
    if not triggers:
        errors.append(f"{name}: no triggers declared (missing 'on:')")
    is_pr = bool(triggers & PR_TRIGGERS)

    if "permissions" not in doc:
        errors.append(f"{name}: missing explicit top-level permissions")
        top_perms: dict = {}
    else:
        top_perms = _check_permissions_block(doc["permissions"], name, errors)
    for scope, level in top_perms.items():
        if level == "write":
            errors.append(
                f"{name}: top-level write scope '{scope}' rejected; write "
                "must be job-scoped and allowlisted"
            )

    secret_refs = {a or b for a, b in SECRET_REF.findall(text)} - {"GITHUB_TOKEN"}
    if is_pr and secret_refs:
        errors.append(
            f"{name}: PR-triggered workflow references secrets "
            f"{sorted(secret_refs)}; fork PRs must never reach repo secrets"
        )
    if is_pr and "pull_request_target" in triggers and re.search(
        r"(pull_request\.head\.(sha|ref)|github\.head_ref|\bhead_ref\b)", text
    ):
        errors.append(
            f"{name}: pull_request_target checks out PR head; that runs "
            "fork code with base-repo privileges"
        )

    jobs = doc.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        errors.append(f"{name}: no jobs declared")
        jobs = {}

    for job_id, job in jobs.items():
        where = f"{name} job '{job_id}'"
        if not isinstance(job, dict):
            errors.append(f"{where}: job is not a mapping")
            continue
        job_perms: dict = {}
        if "permissions" in job:
            job_perms = _check_permissions_block(job["permissions"], where, errors)
        write_scopes = {s for s, lv in job_perms.items() if lv == "write"}
        if is_pr and write_scopes:
            errors.append(
                f"{where}: PR-triggered workflow grants write scopes "
                f"{sorted(write_scopes)}; never allowed, allowlist or not"
            )
        for scope in sorted(write_scopes):
            justification = WRITE_ALLOWLIST.get((name, job_id), {}).get(scope)
            if not justification or len(justification.strip()) < 20:
                errors.append(
                    f"{where}: write scope '{scope}' is not in "
                    "WRITE_ALLOWLIST with a justification"
                )
            else:
                exercised.add((name, job_id, scope))
        if job.get("secrets") == "inherit":
            errors.append(f"{where}: 'secrets: inherit' rejected; pass named secrets")
        if "container" in job:
            _check_image(job["container"], f"{where} container", errors)
        services = job.get("services") or {}
        if not isinstance(services, dict):
            errors.append(f"{where}: services is not a mapping")
            services = {}
        for svc, cfg in services.items():
            _check_image(cfg, f"{where} service '{svc}'", errors)
        # workflow_run + secrets/write needs an origin guard on the job.
        if "workflow_run" in triggers and (secret_refs or write_scopes):
            guard = str(job.get("if", ""))
            if "workflow_run.head_repository" not in guard and \
               "workflow_run.head_branch" not in guard:
                errors.append(
                    f"{where}: workflow_run workflow uses secrets/write but "
                    "job has no head_repository/head_branch origin guard"
                )
        steps = job.get("steps") or []
        if not isinstance(steps, list):
            errors.append(f"{where}: steps is not a list")
            steps = []
        for step in steps:
            if not isinstance(step, dict):
                errors.append(f"{where}: step is not a mapping")
                continue
            with_block = step.get("with") or {}
            if not isinstance(with_block, dict):
                errors.append(f"{where}: step 'with' is not a mapping")
                continue
            if str(with_block.get("persist-credentials", "")).lower() == "true":
                if is_pr:
                    errors.append(
                        f"{where}: persist-credentials: true in a "
                        "PR-triggered workflow"
                    )
                elif not write_scopes:
                    errors.append(
                        f"{where}: persist-credentials: true outside an "
                        "allowlisted write job"
                    )

    seen: set[Path] = set()
    for action, comment in USES_LINE.findall(text):
        _check_uses_line(action, comment, name, errors)
        if action.startswith("./") and not action.startswith("./.github/workflows/"):
            _check_composite(root, action, name, errors, seen)
    return errors, exercised


def check(root: Path) -> list[str]:
    workflows = root / ".github" / "workflows"
    files = sorted(workflows.glob("*.yml")) + sorted(workflows.glob("*.yaml"))
    if not files:
        return ["no workflow YAML files found (scanning nothing is not a pass)"]
    errors: list[str] = []
    exercised: set = set()
    for path in files:
        errs, used = check_workflow(root, path)
        errors.extend(errs)
        exercised |= used
    for (wf, job_id), scopes in sorted(WRITE_ALLOWLIST.items()):
        for scope, justification in sorted(scopes.items()):
            if len((justification or "").strip()) < 20:
                errors.append(
                    f"WRITE_ALLOWLIST {wf} job '{job_id}' scope '{scope}': "
                    "justification missing or too short"
                )
            elif (wf, job_id, scope) not in exercised:
                errors.append(
                    f"WRITE_ALLOWLIST {wf} job '{job_id}' scope '{scope}' is "
                    "stale (no such job-level write grant); remove it"
                )
    return errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args()
    errors = check(Path(args.root))
    for error in errors:
        print(error, file=sys.stderr)
    print(f"Workflow guardrails: {'FAIL' if errors else 'PASS'} "
          f"({len(errors)} error(s))")
    raise SystemExit(bool(errors))
