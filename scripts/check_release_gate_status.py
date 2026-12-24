#!/usr/bin/env python3
"""Offline inventory check for the #207 / #182 release-gate status.

Default mode exits 0 when the checked-in inventory agrees with repository
facts this process can see. A blocked gate does not fail this mode.

``--strict`` exits 1 unless every tracker item is ``Implemented with evidence``.
CI uses the default mode. This script does not authorize live trading.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "docs" / "release-gate-status.json"
DOC_PATH = ROOT / "docs" / "INTEGRATED_DELIVERY_GATES_2026_11_08.md"
ADVISORY_PATH = ROOT / "docs" / "P2P_DEPENDENCY_ADVISORIES.json"
SBOM_PATH = ROOT / "scripts" / "generate_dependency_sbom.py"
LOCK_PATH = ROOT / "services" / "quant-api" / "requirements-lock.txt"
CARGO_LOCK = ROOT / "services" / "p2p-node" / "Cargo.lock"
STATUSES = {"Implemented with evidence", "Partial", "Remaining"}
SHA40 = re.compile(r"^[0-9a-f]{40}$")
CI_RUN_URL = re.compile(r"^https://github\.com/Osiris6900/osiris-eye/actions/runs/[1-9][0-9]*$")
USE = re.compile(r"(?:^|[\s{\[,])['\"]?uses['\"]?\s*:\s*['\"]?([^\s#'\",}\]]+)", re.MULTILINE)
CARGO_PACKAGES = ("hickory-proto", "hickory-resolver", "yamux", "paste")
DIGEST64 = re.compile(r"^[0-9a-f]{64}$")
# #371: these gates can only be satisfied by third parties / independent
# hosts, so flipping the status string is never enough -- a structured,
# candidate-bound independent signoff record is mandatory.
EXTERNAL_SIGNOFF_GATES = {"T06", "T09", "T18", "T20"}
SIGNOFF_FIELDS = {"reviewer", "organization", "candidate_commit",
                  "artifact_sha256", "decision", "date"}
PLACEHOLDER = re.compile(
    r"^(pending|tbd|todo|n/?a|none|unknown|example|placeholder|self|"
    r"operator|author|internal|osiris( eye)?)$", re.IGNORECASE)
# A signoff naming the project, its owner, or a first-party role is a
# self-signoff, however it is padded ("self-review", "internal team",
# "operator Hayat", "Osiris6900"). Token matching keeps surnames such as
# "Selfridge" and legal names such as "Internal Audit Partners LLP"
# representable: rejection needs a placeholder token anywhere, the
# project/owner identity anywhere, or a name made only of first-party
# role words plus generic review vocabulary.
_PLACEHOLDER_TOKENS = {"pending", "tbd", "todo", "none", "unknown",
                       "example", "placeholder", "changeme", "xxx"}
_PROJECT_TOKENS = {"osiris", "osiris6900", "hayat"}
_FIRST_PARTY_TOKENS = {"self", "operator", "internal", "owner", "author",
                       "maintainer", "founder", "developer", "in", "house",
                       "first", "party", "project", "eye"}
_GENERIC_NAME_TOKENS = {"the", "of", "and", "review", "reviewer", "team",
                        "audit", "security", "assurance", "independent",
                        "external", "lead", "ltd", "llp", "inc", "company",
                        "group"}


def _is_non_independent_name(value: object) -> bool:
    if not isinstance(value, str):
        return True
    tokens = re.findall(r"[a-z0-9]+", value.lower())
    if not tokens or PLACEHOLDER.fullmatch(value.strip()):
        return True
    if _PLACEHOLDER_TOKENS & set(tokens) or _PROJECT_TOKENS & set(tokens):
        return True
    meaningful = [token for token in tokens
                  if token not in _GENERIC_NAME_TOKENS]
    return bool(meaningful) and all(
        token in _FIRST_PARTY_TOKENS for token in meaningful)


def _is_filler_hex(value: object) -> bool:
    """Repeated-block hex (``bbbb…``, ``abab…``, ``0123…abcdef`` x4).

    A real SHA-256 of downloaded evidence bytes is never a short block
    repeated to length; template filler is. The artifact digest has no
    other offline verification, so filler must not bind a signoff.
    """
    if not isinstance(value, str) or not value:
        return True
    return any(
        value == (value[:period] * (len(value) // period + 1))[:len(value)]
        for period in range(1, len(value) // 2 + 1)
    )


def _signoff_errors(item: dict) -> list[str]:
    signoff = item.get("independent_signoff")
    if not isinstance(signoff, dict) or set(signoff) != SIGNOFF_FIELDS:
        return [f"{item.get('id')}: implemented status requires an "
                "independent_signoff record (reviewer, organization, "
                "candidate_commit, artifact_sha256, decision, date)"]
    errors = []
    for field in ("reviewer", "organization"):
        value = signoff[field]
        if (not isinstance(value, str) or len(value.strip()) < 3
                or _is_non_independent_name(value)):
            errors.append(f"{item['id']}: signoff {field} must name an "
                          "independent third party, not a placeholder or "
                          "the project owner/operator (self-signoff)")
    if signoff["candidate_commit"] not in (item.get("evidence_commits") or []):
        errors.append(f"{item['id']}: signoff candidate_commit must be one "
                      "of evidence_commits")
    if (not isinstance(signoff["artifact_sha256"], str)
            or not DIGEST64.fullmatch(signoff["artifact_sha256"])
            or _is_filler_hex(signoff["artifact_sha256"])):
        errors.append(f"{item['id']}: signoff artifact_sha256 must be the "
                      "SHA-256 of downloaded evidence bytes, not "
                      "repeated-hex template filler")
    if signoff["decision"] != "approved_paper_only":
        errors.append(f"{item['id']}: signoff decision must be approved_paper_only")
    try:
        signed = date.fromisoformat(signoff["date"])
        if signed > date.today():
            raise ValueError
    except (TypeError, ValueError):
        errors.append(f"{item['id']}: signoff date must be a past ISO date")
    return errors


def action_counts(root: Path) -> tuple[int, int, int]:
    workflows = root / ".github" / "workflows"
    files = sorted(workflows.glob("*.yml")) + sorted(workflows.glob("*.yaml"))
    pinned = mutable = 0
    for path in files:
        for action in USE.findall(path.read_text(encoding="utf-8")):
            if action.startswith("./"):
                continue
            revision = action.rsplit("@", 1)[-1] if "@" in action else ""
            if len(revision) == 40 and all(c in "0123456789abcdefABCDEF" for c in revision):
                pinned += 1
            else:
                mutable += 1
    return len(files), pinned, mutable


def discover_cargo_locks(root: Path) -> list[Path]:
    """Every Cargo.lock in the repository, not a hand-maintained subset.

    A lockfile added anywhere (e.g. a fuzz harness root) must be covered by
    the advisory scan and by these facts; a fixed list silently excluded
    ``services/p2p-node/fuzz/Cargo.lock`` (#348).
    """
    return sorted(
        path for path in root.rglob("Cargo.lock")
        if not {".git", "target", "node_modules"} & set(path.relative_to(root).parts)
    )


def cargo_versions(path: Path) -> dict[str, list[str]]:
    found = {name: [] for name in CARGO_PACKAGES}
    current = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("name = "):
            current = line.split('"', 2)[1]
        elif line.startswith("version = ") and current in found:
            found[current].append(line.split('"', 2)[1])
            current = None
    return found


# Non-Cargo dependency inputs the advisory scan and SBOM inventory must
# both cover; a scan that silently drops one (e.g. the npm lock) is not
# a matching inventory even if every remaining digest agrees (#348/T01).
ADVISORY_REQUIRED_INPUTS = frozenset({
    "apps/web/package-lock.json",
    "services/quant-api/pyproject.toml",
    "services/quant-api/requirements-lock.txt",
})


def advisory_inputs_match(root: Path, inputs: object,
                          lock_relatives: set[str]) -> bool:
    """True only when the advisory report covers and matches the worktree.

    Coverage means every Cargo.lock plus every required non-Cargo input;
    matching means each recorded SHA-256 equals the current file bytes.
    Missing files, malformed entries, or paths escaping the repository
    fail closed (False) instead of raising or being skipped.
    """
    if not isinstance(inputs, dict):
        return False
    if not (lock_relatives | ADVISORY_REQUIRED_INPUTS).issubset(inputs):
        return False  # advisory scan does not cover every dependency input
    for relative, meta in inputs.items():
        if (not isinstance(relative, str) or not isinstance(meta, dict)
                or Path(relative).is_absolute()
                or ".." in Path(relative).parts):
            return False
        try:
            digest = hashlib.sha256((root / relative).read_bytes()).hexdigest()
        except OSError:
            return False
        if digest != meta.get("sha256"):
            return False
    return True


def collect_facts(root: Path) -> dict:
    files, pinned, mutable = action_counts(root)
    advisory = json.loads((root / "docs" / "P2P_DEPENDENCY_ADVISORIES.json").read_text(encoding="utf-8"))
    inputs = advisory["source"]["inputs"]
    lock_relatives = {str(path.relative_to(root)) for path in discover_cargo_locks(root)}
    match = advisory_inputs_match(root, inputs, lock_relatives)
    locks = discover_cargo_locks(root)
    if not locks:
        raise ValueError("no Cargo.lock found in repository")
    versions = {name: [] for name in CARGO_PACKAGES}
    for lock_path in locks:
        for name, seen in cargo_versions(lock_path).items():
            for version in seen:
                if version not in versions[name]:
                    versions[name].append(version)
    sbom = (root / "scripts" / "generate_dependency_sbom.py").read_text(encoding="utf-8")
    lock = (root / "services" / "quant-api" / "requirements-lock.txt").read_text(encoding="utf-8")
    return {
        "workflow_files": files,
        "pinned_action_uses": pinned,
        "mutable_action_uses": mutable,
        "advisory_inputs_match_worktree": match,
        "advisory_source_commit": advisory["source"]["commit"],
        "sbom_marks_python_unresolved": (
            '{"name": "osiris:python-deployment-resolution", "value": "unresolved"}' in sbom
        ),
        "python_lock_schema": lock.splitlines()[0].removeprefix("# schema: ").strip(),
        "cargo_versions": {name: versions[name] for name in CARGO_PACKAGES},
        "cargo_lockfiles": [str(path.relative_to(root)) for path in locks],
    }


def validate(manifest: dict, facts: dict) -> list[str]:
    errors = []
    if manifest.get("schema") != "osiris.release-gate-inventory.v1":
        errors.append("schema mismatch")
    if manifest.get("live_trading_authorized") is not False:
        errors.append("live_trading_authorized must be false")
    if not SHA40.fullmatch(str(manifest.get("baseline_commit", ""))):
        errors.append("baseline_commit must be a 40-character sha")
    declared = manifest.get("facts")
    if not isinstance(declared, dict):
        return errors + ["facts object required"]
    for key in (
        "mutable_action_uses",
        "pinned_action_uses",
        "workflow_files",
        "advisory_inputs_match_worktree",
        "advisory_source_commit",
        "sbom_marks_python_unresolved",
        "python_lock_schema",
    ):
        if declared.get(key) != facts.get(key):
            errors.append(f"facts.{key} does not match the worktree (declared={declared.get(key)!r}, actual={facts.get(key)!r})")
    # Absolute fail-closed facts (#348): honestly declaring a stale
    # advisory scan or an unresolved-Python SBOM in the inventory must
    # not make the checker pass -- agreement with a bad state is still
    # a bad state. Refreshing facts cannot launder either one.
    if facts.get("advisory_inputs_match_worktree") is not True:
        errors.append(
            "advisory report does not cover/match the current dependency "
            "inputs; regenerate the advisory scan and SBOM inventory")
    if facts.get("sbom_marks_python_unresolved") is not False:
        errors.append(
            "SBOM marks Python deployment resolution unresolved; supply "
            "the hashed Python lock so the SBOM inventories exact pins")
    expected_versions = {}
    for name in CARGO_PACKAGES:
        seen = facts["cargo_versions"][name]
        expected_versions[name] = seen[0] if len(seen) == 1 else seen
    if declared.get("cargo_versions") != expected_versions:
        errors.append("facts.cargo_versions do not match the Cargo.lock files")
    if declared.get("cargo_lockfiles") != facts.get("cargo_lockfiles"):
        errors.append("facts.cargo_lockfiles do not match the Cargo.lock files in the repository")
    items = manifest.get("items")
    if not isinstance(items, list) or [item.get("id") for item in items] != [f"T{i:02d}" for i in range(1, 21)]:
        return errors + ["items must be T01 through T20 in order"]
    for item in items:
        status = item.get("status")
        if status not in STATUSES:
            errors.append(f"{item.get('id')}: invalid status")
            continue
        if item.get("acceptance_satisfied") is not (status == "Implemented with evidence"):
            errors.append(f"{item.get('id')}: acceptance_satisfied must match implemented status")
        evidence = item.get("evidence")
        commits = item.get("evidence_commits")
        if evidence is not None and (
            not isinstance(evidence, list)
            or any(not isinstance(e, str) or not e.strip() for e in evidence)
            or len(set(evidence)) != len(evidence)
        ):
            errors.append(f"{item.get('id')}: evidence must be unique non-empty strings")
        if commits is not None and (
            not isinstance(commits, list)
            or any(not isinstance(c, str) or not SHA40.fullmatch(c) for c in commits)
            or len(set(commits)) != len(commits)
        ):
            errors.append(f"{item.get('id')}: every evidence_commit must be a unique 40-character sha")
        if status == "Implemented with evidence":
            if not isinstance(evidence, list) or not evidence or not any(
                isinstance(entry, str) and CI_RUN_URL.fullmatch(entry)
                for entry in evidence
            ):
                errors.append(f"{item.get('id')}: implemented status requires a passing CI run URL")
            if not isinstance(commits, list) or not commits or not all(
                isinstance(entry, str) and SHA40.fullmatch(entry) for entry in commits
            ):
                errors.append(f"{item.get('id')}: implemented status requires merged commit SHAs, every entry a full SHA")
            if not isinstance(evidence, list) or not evidence or not all(
                isinstance(entry, str) and entry.strip() for entry in evidence
            ):
                errors.append(f"{item.get('id')}: implemented status requires bound evidence entries")
            if item.get("id") in EXTERNAL_SIGNOFF_GATES:
                errors.extend(_signoff_errors(item))
        elif not isinstance(item.get("blocker"), str) or not item["blocker"].strip():
            errors.append(f"{item.get('id')}: blocker required")
        open_prs = item.get("open_prs")
        if (not isinstance(open_prs, list)
                or any(type(number) is not int or number <= 0 for number in open_prs)
                or len(set(open_prs)) != len(open_prs)):
            errors.append(f"{item.get('id')}: open_prs must be unique positive integers")
        errors.extend(validate_expected_artifact(item))
    return errors


# Gates whose acceptance still needs an external capture must name the
# evidence template that capture has to conform to (extracted from the
# closed-unmerged Cursor PR #288; its templates landed via 4376d4d but
# this checker enforcement did not). T03 has since been implemented with
# evidence, so its template is validated when named but no longer
# required; the still-blocking gates must name theirs.
EXPECTED_ARTIFACT_REQUIRED = frozenset({"T04", "T06", "T09", "T14", "T20"})
EXPECTED_ARTIFACT_ALLOWED = EXPECTED_ARTIFACT_REQUIRED | {"T03"}


def validate_expected_artifact(item: dict) -> list[str]:
    """Templates describe a future capture. They are not a passing CI run."""
    artifact = item.get("expected_artifact")
    if item.get("id") not in EXPECTED_ARTIFACT_ALLOWED:
        return [f"{item.get('id')}: unexpected expected_artifact"] if artifact else []
    if artifact is None and item.get("id") not in EXPECTED_ARTIFACT_REQUIRED:
        return []
    if not isinstance(artifact, str) or not artifact.endswith(".schema.json"):
        return [f"{item.get('id')}: expected_artifact template required"]
    relative = Path(artifact)
    if relative.is_absolute() or ".." in relative.parts:
        return [f"{item.get('id')}: expected_artifact must stay in the repository"]
    path = ROOT / relative
    if not path.is_file():
        return [f"{item.get('id')}: expected_artifact missing"]
    try:
        template = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return [f"{item.get('id')}: expected_artifact is not JSON"]
    if not isinstance(template, dict):
        return [f"{item.get('id')}: expected_artifact is not a JSON object"]
    errors = []
    if template.get("schema") != "osiris.evidence-template.v1":
        errors.append(f"{item.get('id')}: evidence template schema mismatch")
    tracker_items = template.get("tracker_items")
    if not isinstance(tracker_items, list) or item.get("id") not in tracker_items:
        errors.append(f"{item.get('id')}: template does not name this tracker item")
    retention = template.get("retention")
    if not isinstance(retention, str) or not retention.startswith("docs/evidence/captured/") or not retention.endswith(".json"):
        errors.append(f"{item.get('id')}: retention must be docs/evidence/captured/*.json")
    criteria = template.get("pass_criteria")
    if not isinstance(criteria, list) or not criteria or any(not isinstance(line, str) or not line.strip() for line in criteria):
        errors.append(f"{item.get('id')}: pass_criteria required")
    fields = template.get("required_fields")
    if not isinstance(fields, list) or not fields or any(
        not isinstance(field, dict) or not isinstance(field.get("name"), str) or not field["name"].strip()
        or not isinstance(field.get("type"), str) or not field["type"].strip()
        for field in fields
    ):
        errors.append(f"{item.get('id')}: required_fields required")
    return errors


def validate_evidence_paths(manifest: dict, root: Path) -> list[str]:
    """Local evidence entries must point at files that still exist.

    Entries are either URLs, retained-artifact names (which contain spaces,
    e.g. ``capacity-report-<run>-1 (downloaded ZIP SHA-256: ...)``), or
    repository-relative paths. Only the last kind can be checked offline;
    a renamed or deleted evidence file must fail the inventory check
    instead of leaving a dangling pointer in the ledger (#348).
    """
    errors = []
    for item in manifest.get("items", []):
        evidence = item.get("evidence")
        if not isinstance(evidence, list):
            continue
        for entry in evidence:
            if not isinstance(entry, str) or entry.startswith(("http://", "https://")):
                continue
            if "/" not in entry or any(char.isspace() for char in entry):
                continue  # retained-artifact name, not a repository path
            relative = Path(entry)
            if relative.is_absolute() or ".." in relative.parts:
                errors.append(f"{item.get('id')}: evidence path must stay in the repository: {entry}")
            elif not (root / relative).is_file():
                errors.append(f"{item.get('id')}: evidence path does not exist: {entry}")
    return errors


COUNT_CLAIMS = (
    re.compile(r"(\d+)\s+(?:[Ii]mplemented with evidence|evidenced)\s*/\s*(\d+)\s+[Pp]artial\s*/\s*(\d+)\s+[Rr]emaining"),
    re.compile(r"(\d+)\s+(?:implemented with evidence|evidenced),\s*(\d+)\s+partial\s+and\s+(\d+)\s+remaining"),
)

# Present-tense workflow/pin inventory claims in the gate doc must agree
# with the JSON facts (which validate() binds to the worktree). Dated or
# historical snapshots use different phrasing and are not matched, so a
# stale "current inventory" number fails instead of drifting silently.
PIN_CLAIMS = (
    re.compile(r"(?:current inventory is|inventory now)\s+(\d+) workflow files,\s*(\d+) pinned\s*/\s*(\d+) mutable"),
    re.compile(r"\((\d+) workflow files,\s*(\d+) pinned\s*/\s*(\d+) mutable"),
)


def validate_document(manifest: dict, document: str) -> list[str]:
    errors = []
    counts = {"Implemented with evidence": 0, "Partial": 0, "Remaining": 0}
    for item in manifest["items"]:
        if item.get("status") in counts:
            counts[item["status"]] += 1
    expected = (counts["Implemented with evidence"], counts["Partial"], counts["Remaining"])
    claims = [tuple(int(part) for part in match.groups())
              for pattern in COUNT_CLAIMS for match in pattern.finditer(document)]
    if not claims:
        errors.append("gate doc states no Implemented/Partial/Remaining counts to check against the JSON")
    for claim in claims:
        if claim != expected:
            errors.append(
                f"gate doc counts {claim[0]}/{claim[1]}/{claim[2]} do not match "
                f"release-gate-status.json counts {expected[0]}/{expected[1]}/{expected[2]}"
            )
    facts = manifest.get("facts") or {}
    expected_pins = (facts.get("workflow_files"), facts.get("pinned_action_uses"),
                     facts.get("mutable_action_uses"))
    pin_claims = [tuple(int(part) for part in match.groups())
                  for pattern in PIN_CLAIMS for match in pattern.finditer(document)]
    if not pin_claims:
        errors.append("gate doc states no current workflow/pinned-action inventory to check against the JSON facts")
    for claim in pin_claims:
        if claim != expected_pins:
            errors.append(
                f"gate doc current inventory {claim[0]} workflow files, "
                f"{claim[1]} pinned / {claim[2]} mutable does not match "
                f"release-gate-status.json facts {expected_pins[0]} workflow "
                f"files, {expected_pins[1]} pinned / {expected_pins[2]} mutable"
            )
    for item in manifest["items"]:
        matched = False
        for line in document.splitlines():
            if line.lstrip().startswith("|") and item["id"] in line and item["status"] in line and item["tracker_item"] in line:
                matched = True
                break
        if not matched:
            errors.append(f"{item['id']}: status table row missing from the gate doc")
    return errors


def commit_exists(sha: str, root: Path = ROOT) -> bool:
    if not isinstance(sha, str) or not SHA40.fullmatch(sha):
        return False
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def commit_in_history(sha: str, root: Path = ROOT) -> bool:
    """True only when ``sha`` is an ancestor of HEAD (present in repo history)."""
    if not commit_exists(sha, root):
        return False
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, "HEAD"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def is_shallow_repository(root: Path = ROOT) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def validate_commit_bindings(manifest: dict, facts: dict, root: Path = ROOT) -> list[str]:
    """Fail closed on commits that cannot be verified in this repository.

    The advisory source commit and the baseline must be present in repo
    history (ancestors of HEAD): a squash-merged or side-branch-only SHA
    cannot be verified from a fresh clone. Every ``evidence_commits`` entry
    must at least exist as a commit object; implemented gates additionally
    require their evidence commits to be in history, so an implemented
    status is bound to merged, reachable evidence (#348).

    A shallow checkout (the default depth-1 ``actions/checkout`` in the
    main CI ``python`` job) contains none of that history, so bindings
    cannot be verified there at all: report that single explicit reason
    and still fail closed. The enforcing inventory workflow checks out
    with ``fetch-depth: 0`` and verifies every binding for real.
    """
    if is_shallow_repository(root):
        return [
            "shallow checkout: commit bindings cannot be verified without "
            "full history; fetch full history (fetch-depth: 0) to verify "
            "baseline, advisory source, and evidence commits"
        ]
    errors = []
    if not commit_in_history(str(manifest.get("baseline_commit", "")), root):
        errors.append("baseline_commit is not in this repository history")
    advisory_commit = str(facts.get("advisory_source_commit", ""))
    if not commit_in_history(advisory_commit, root):
        errors.append(
            f"advisory_source_commit {advisory_commit} is not present in this "
            "repository history; regenerate or rebind the advisory report to a "
            "reachable commit with identical inputs"
        )
    for item in manifest.get("items", []):
        commits = item.get("evidence_commits")
        if not isinstance(commits, list):
            if commits is not None:
                errors.append(f"{item.get('id')}: evidence_commits must be a list")
            continue
        for entry in commits:
            if not isinstance(entry, str) or not SHA40.fullmatch(entry):
                errors.append(f"{item.get('id')}: evidence_commits entry is not a full SHA: {entry!r}")
            elif item.get("status") == "Implemented with evidence":
                if not commit_in_history(entry, root):
                    errors.append(f"{item.get('id')}: implemented evidence commit not in repository history: {entry}")
            elif not commit_exists(entry, root):
                errors.append(f"{item.get('id')}: evidence commit does not exist in this repository: {entry}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--refresh-facts", action="store_true", help="Update checked-in inventory facts from this worktree; preserve gate statuses and evidence")
    parser.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    args = parser.parse_args(argv)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    facts = collect_facts(ROOT)
    if args.refresh_facts:
        manifest["facts"] = {
            "mutable_action_uses": facts["mutable_action_uses"],
            "pinned_action_uses": facts["pinned_action_uses"],
            "workflow_files": facts["workflow_files"],
            "advisory_inputs_match_worktree": facts["advisory_inputs_match_worktree"],
            "advisory_source_commit": facts["advisory_source_commit"],
            "sbom_marks_python_unresolved": facts["sbom_marks_python_unresolved"],
            "python_lock_schema": facts["python_lock_schema"],
            "cargo_versions": {name: values[0] if len(values) == 1 else values for name, values in facts["cargo_versions"].items()},
            "cargo_lockfiles": facts["cargo_lockfiles"],
        }
        if not commit_exists(manifest.get("baseline_commit", "")):
            baseline = subprocess.run(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()
            manifest["baseline_commit"] = baseline
        args.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(f"Refreshed inventory facts in {args.manifest}; review and commit this change before CI.")
    errors = validate(manifest, facts)
    errors.extend(validate_evidence_paths(manifest, ROOT))
    errors.extend(validate_document(manifest, DOC_PATH.read_text(encoding="utf-8")))
    errors.extend(validate_commit_bindings(manifest, facts, ROOT))
    if args.strict:
        for item in manifest.get("items", []):
            if item.get("status") == "Implemented with evidence":
                for sha in item.get("evidence_commits") or []:
                    if not commit_exists(sha):
                        errors.append(f"{item.get('id')}: evidence commit {sha} is not in this repository")
        pending = [item["id"] for item in manifest.get("items", []) if item.get("status") != "Implemented with evidence"]
        if pending:
            errors.append("strict mode blocked by " + ", ".join(pending))
    counts = {}
    for item in manifest.get("items", []):
        counts[item.get("status")] = counts.get(item.get("status"), 0) + 1
    print(json.dumps({
        "passed": not errors,
        "baseline_commit": manifest.get("baseline_commit"),
        "live_trading_authorized": manifest.get("live_trading_authorized"),
        "counts": counts,
        "errors": errors,
    }, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
