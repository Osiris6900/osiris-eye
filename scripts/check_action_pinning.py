"""Fail-closed ratchet for third-party GitHub Actions references.

Parses workflow YAML properly (duplicate keys rejected, escaped keys
decoded) and scans every ``uses:`` (job-level reusable workflows and step
actions), every ``container:``/``services:`` image, and local composite
actions under ``.github/actions/``. Explicit top-level ``permissions:``
are required, ``write-all`` is rejected at any level, and no permission
may be ``write`` except the documented dispatch-only exceptions below -- a
job must not silently escalate beyond the read-only top level.
This does not establish that pinned commits have been independently audited.
"""
import argparse
import re
from pathlib import Path

import yaml

SHA = re.compile(r"^[0-9a-fA-F]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-fA-F]{64}$")

# Write exceptions are dispatch-only release jobs (below). The
# ghost-sniffer lock-refresh workflow is PR-triggered read-only
# (owner decision 2026-12-22): refreshed Cargo.lock returns as an
# artifact for a human to commit, so it needs no exception here.
KNOWN_SCOPES = {
    "actions", "attestations", "checks", "contents", "deployments",
    "discussions", "id-token", "issues", "models", "packages", "pages",
    "pull-requests", "repository-projects", "security-events", "statuses",
}
WRITE_EXCEPTIONS = {
    # release-pipeline.yml: workflow_dispatch only (owner-initiated, no
    # PR/fork path); attest/release jobs run no repo code. Justifications
    # in scripts/check_workflow_guardrails.py WRITE_ALLOWLIST.
    ("release-pipeline.yml", "id-token"),
    ("release-pipeline.yml", "attestations"),
    ("release-pipeline.yml", "contents"),
}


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


def _reference_error(action) -> str | None:
    if not isinstance(action, str) or not action.strip():
        return "uses reference must be non-empty text"
    action = action.strip()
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
        return f"mutable action reference {action}"
    return None


def _image_error(image) -> str | None:
    if not isinstance(image, str) or not image.strip():
        return "container image must be non-empty text"
    image = image.strip()
    if image.startswith("/") or image.startswith("../"):
        return f"container image escapes the repository: {image}"
    if image.startswith("./") or image == "Dockerfile" or image.endswith("/Dockerfile"):
        if ".." in Path(image).parts:
            return f"container image escapes the repository: {image}"
        return None
    if "@" not in image or not DIGEST.fullmatch(image.rsplit("@", 1)[-1]):
        return f"unpinned container image {image}"
    return None


def _permissions_errors(value, filename, *, top_level: bool) -> list[str]:
    errors = []
    if isinstance(value, str):
        # ``permissions: write-all`` / ``read-all`` grant every scope; the
        # explicit-mapping form is required so grants stay reviewable.
        errors.append(f"{filename}: permissions must be an explicit mapping, not {value!r}")
        return errors
    if not isinstance(value, dict):
        errors.append(f"{filename}: permissions must be a mapping")
        return errors
    for scope, level in value.items():
        if scope not in KNOWN_SCOPES:
            errors.append(f"{filename}: unknown permission scope {scope!r}")
        elif level not in ("read", "write", "none"):
            errors.append(f"{filename}: invalid permission level {scope}: {level!r}")
        elif level == "write" and (top_level or (Path(filename).name, scope) not in WRITE_EXCEPTIONS):
            errors.append(
                f"{filename}: write permission {scope!r} is not allowlisted; "
                "workflows run untrusted code and must stay read-only"
            )
    return errors


def inspect(text, filename, *, require_permissions=True, require_jobs=False):
    errors = []
    try:
        data = yaml.load(text, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as error:
        return [f"{filename}: invalid workflow YAML: {error}"]
    if not isinstance(data, dict):
        return [f"{filename}: workflow must be a YAML mapping"]
    if require_permissions:
        if "permissions" not in data:
            errors.append(f"{filename}: missing explicit top-level permissions")
        else:
            errors.extend(_permissions_errors(data["permissions"], filename, top_level=True))

    def check_uses(value):
        if error := _reference_error(value):
            errors.append(f"{filename}: {error}")

    def check_image(value):
        if error := _image_error(value):
            errors.append(f"{filename}: {error}")

    def walk_steps(steps):
        if not isinstance(steps, list):
            errors.append(f"{filename}: steps must be a list")
            return
        for step in steps:
            if not isinstance(step, dict):
                errors.append(f"{filename}: step must be a mapping")
            elif "uses" in step:
                check_uses(step["uses"])

    def walk_job(job):
        if not isinstance(job, dict):
            errors.append(f"{filename}: job must be a mapping")
            return
        if "uses" in job:
            check_uses(job["uses"])
        if "permissions" in job:
            errors.extend(_permissions_errors(job["permissions"], filename, top_level=False))
        if "container" in job:
            container = job["container"]
            if isinstance(container, str):
                check_image(container)
            elif isinstance(container, dict) and "image" in container:
                check_image(container["image"])
            else:
                errors.append(f"{filename}: container must declare an image")
        if "services" in job:
            services = job["services"]
            if not isinstance(services, dict):
                errors.append(f"{filename}: services must be a mapping")
            else:
                for service in services.values():
                    if isinstance(service, dict) and "image" in service:
                        check_image(service["image"])
                    elif isinstance(service, str):
                        check_image(service)
                    else:
                        errors.append(
                            f"{filename}: service must declare an image")
        if "steps" in job:
            walk_steps(job["steps"])

    jobs = data.get("jobs")
    if isinstance(jobs, dict) and jobs:
        for job in jobs.values():
            walk_job(job)
    elif require_jobs:
        errors.append(f"{filename}: workflow must declare at least one job")
    elif isinstance(jobs, dict):
        pass  # fragment/composite inspection: empty jobs is not a gate claim
    elif jobs is not None:
        errors.append(f"{filename}: jobs must be a mapping")
    # Composite action definition (runs:) and bare fragments in tests.
    runs = data.get("runs")
    if isinstance(runs, dict):
        if "image" in runs:
            check_image(runs["image"])
        if "steps" in runs:
            walk_steps(runs["steps"])
    if "steps" in data:
        walk_steps(data["steps"])

    return errors


def check(root):
    root = Path(root)
    files = sorted(set(root.glob("*.yml")) | set(root.glob("*.yaml")))
    if not files:
        return ["no workflow YAML files found"]
    errors = []
    for path in files:
        errors.extend(inspect(path.read_text(encoding="utf-8"), str(path),
                              require_jobs=True))
    # Local composite actions referenced as ./.github/actions/<name> live
    # beside the workflows directory; scan them with the same rules (they
    # have no permissions block of their own).
    actions = root.parent / "actions"
    if actions.is_dir():
        for path in sorted(actions.rglob("action.yml")) + sorted(actions.rglob("action.yaml")):
            errors.extend(inspect(
                path.read_text(encoding="utf-8"), str(path),
                require_permissions=False,
            ))
    return errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workflows", default=".github/workflows")
    args = parser.parse_args()
    errors = check(args.workflows)
    for error in errors:
        print(error)
    raise SystemExit(bool(errors))
