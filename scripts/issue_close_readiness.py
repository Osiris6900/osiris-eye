#!/usr/bin/env python3
"""Issue-close readiness checker: which open issues may honestly close?

Code for the 33 open issues below has largely merged (speed rounds
#716-#750), but every issue still has acceptance items that only external
evidence can satisfy: a genuine independent second host, an independent
reviewer, a vendor licence, an owner signoff, or a real deployment. This
checker is the automation for the day that evidence arrives:

* ``REGISTRY`` lists every open issue, a summary of the merged code, and
  the exact remaining external acceptance items, each with an evidence
  type.
* Evidence is dropped as one JSON file per issue in an evidence
  directory (default ``docs/external-evidence/``), named ``<issue>.json``
  (schema documented in ``docs/ISSUE_CLOSE_READINESS.md``).
* Validation is fail-closed. Placeholder, unsigned, draft, same-host,
  overlay-only (e.g. Tailscale-only), keyless/unlicensed-feed, expired,
  future-dated, or live-trading-claiming evidence is rejected with a
  named reason. An issue is ``close_ready`` only when *every* remaining
  item has valid evidence.
* ``--prepare-close-comments DIR`` writes a draft close comment for
  close-ready issues only. It never closes an issue and never posts
  anything; a human reviews the draft and closes manually.

PAPER-ONLY: ``live_trading_authorized`` stays false. Evidence claiming
live trading is authorized is rejected, never honoured. With no evidence
present the honest result is 0/33 close-ready.

Exit codes:
    0  scan completed (any number of issues may be close-ready)
    1  ``--require-ready`` was given and no selected issue is close-ready,
       or ``--strict`` was given and invalid/unrecognized evidence exists
    2  usage or I/O error (e.g. an explicitly named evidence directory
       does not exist, or an unknown ``--issue`` number)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "osiris.issue-close-evidence.v1"
DEFAULT_EVIDENCE_DIR = ROOT / "docs" / "external-evidence"

EVIDENCE_TYPES = (
    "independent_host",
    "independent_reviewer",
    "vendor_licence",
    "owner_signoff",
    "deployment",
)


def _item(item_id: str, evidence_type: str, description: str) -> dict:
    return {"id": item_id, "evidence_type": evidence_type,
            "description": description}


_HOST = "genuine independent second-host run (distinct machines; same-host processes and overlay-only/Tailscale reachability do not count)"
_REVIEW = "signed report from a reviewer independent of the owner and of the code authors"
_LICENCE = "executed vendor licence/entitlement covering the data or venue use (keyless/unlicensed feeds do not count)"
_OWNER = "explicit owner acceptance signoff against the issue checklist"
_DEPLOY = "real deployment record (environment + deployed commit) signed by the operator"


def _issue(title: str, merged: str, items: list[dict]) -> dict:
    return {"title": title, "merged_code_summary": merged, "items": items}


# Registry of the 33 issues open at main 9e27ff0 (after merged PRs
# #716-#750). Summaries name merged work only; nothing here claims the
# external acceptance in "items" has happened.
REGISTRY: dict[int, dict] = {
    415: _issue(
        "Advanced R&D: distributed/federated AI, causal research, adversarial simulation, agents, marketplace, acceleration, zero trust, lineage, formal methods",
        "Future/institutional R&D slices merged (#750, #744 durable AI, #730 AI); research modules are paper-only prototypes.",
        [_item("multi-host-research-run", "independent_host", _HOST),
         _item("research-review", "independent_reviewer", _REVIEW),
         _item("scope-and-funding-decision", "owner_signoff", _OWNER)]),
    414: _issue(
        "Platform expansion: exchanges, derivatives, arbitrage, alternative data, regime, simulation, treasury, tenancy, IAM, compliance, billing, reporting",
        "Expansion endpoints and modules merged (#728, #747, #750); gated, paper-only.",
        [_item("venue-and-altdata-licences", "vendor_licence", _LICENCE),
         _item("expansion-review", "independent_reviewer", _REVIEW),
         _item("tenancy-billing-go-live-decision", "owner_signoff", _OWNER)]),
    413: _issue(
        "Institutional hardening: backtests, ML lifecycle, routing, optimization, microstructure, events, storage, DR, security and observability",
        "Hardening slices merged (#726 ops, #727 trading, #731/#734 DR, #743 security, #740 release).",
        [_item("independent-dr-and-storage-run", "independent_host", _HOST),
         _item("hardening-audit", "independent_reviewer", _REVIEW),
         _item("staging-deployment", "deployment", _DEPLOY)]),
    409: _issue(
        "[INTEGRATION MASTER] Seven parallel acceptance tracks after platform20 MVP (#408)",
        "Integration E2E and cross-module acceptance code merged (#721 #412 E2E, #738 convergence in real P2P runtime).",
        [_item("cross-host-integration-run", "independent_host", _HOST),
         _item("integration-acceptance-review", "independent_reviewer", _REVIEW),
         _item("master-acceptance-signoff", "owner_signoff", _OWNER)]),
    405: _issue(
        "[NETWORK MASTER] End-to-end P2P hardening, acceptance and release blockers",
        "P2P hardening merged (#724, #729 network, #738 convergence wired into runtime, #741 network checker, #736 attestation).",
        [_item("two-host-p2p-acceptance", "independent_host", _HOST),
         _item("network-release-review", "independent_reviewer", _REVIEW)]),
    400: _issue(
        "[Advanced platform] Research experiment registry",
        "Registry/research modules merged in expansion rounds (#728, #747, #750).",
        [_item("registry-acceptance", "owner_signoff", _OWNER),
         _item("research-governance-review", "independent_reviewer", _REVIEW)]),
    399: _issue(
        "[Advanced platform] Operational command centre",
        "Command-centre/dashboard code merged (#735 dashboard sentiment gate, #726 ops).",
        [_item("command-centre-deployment", "deployment", _DEPLOY),
         _item("operations-acceptance", "owner_signoff", _OWNER)]),
    397: _issue(
        "[Advanced platform] Distributed state reconciliation",
        "Reconciliation/convergence code merged and wired into the P2P runtime (#738).",
        [_item("multi-host-reconciliation-run", "independent_host", _HOST),
         _item("reconciliation-acceptance", "owner_signoff", _OWNER)]),
    396: _issue(
        "[Advanced platform] Liquidity intelligence",
        "Liquidity/signal modules merged (#727 trading, #728 expansion); keyless stream validation merged (#739, licensed:false).",
        [_item("licensed-liquidity-data", "vendor_licence", _LICENCE),
         _item("liquidity-acceptance", "owner_signoff", _OWNER)]),
    395: _issue(
        "[Advanced platform] Portfolio attribution",
        "Attribution modules merged in expansion/trading rounds (#727, #728).",
        [_item("real-portfolio-validation", "owner_signoff", _OWNER),
         _item("attribution-method-review", "independent_reviewer", _REVIEW)]),
    394: _issue(
        "[Advanced platform] Shadow trading engine",
        "Shadow/paper engine merged (#727 trading, paper ledger rounds); paper-only.",
        [_item("sustained-shadow-run", "independent_host", _HOST),
         _item("shadow-results-acceptance", "owner_signoff", _OWNER)]),
    393: _issue(
        "[Advanced platform] Model drift monitor",
        "Drift/monitoring code merged (#730 AI, #732, #744 durable AI).",
        [_item("model-risk-review", "independent_reviewer", _REVIEW),
         _item("drift-threshold-acceptance", "owner_signoff", _OWNER)]),
    392: _issue(
        "[Advanced platform] Feature store and lineage",
        "Feature-store/lineage code merged (#728, #747 expansion endpoints).",
        [_item("feature-store-deployment", "deployment", _DEPLOY),
         _item("lineage-acceptance", "owner_signoff", _OWNER)]),
    391: _issue(
        "[Advanced platform] Signal conflict resolver",
        "Signal/conflict code merged (#727 trading, #735 dashboard sentiment gate).",
        [_item("signal-logic-review", "independent_reviewer", _REVIEW),
         _item("resolver-acceptance", "owner_signoff", _OWNER)]),
    389: _issue(
        "[Advanced platform] Execution transaction cost analysis",
        "TCA modules merged (#727 trading); no real broker execution data yet.",
        [_item("broker-execution-data-rights", "vendor_licence", _LICENCE),
         _item("tca-acceptance", "owner_signoff", _OWNER)]),
    388: _issue(
        "[Advanced platform] Portfolio stress testing",
        "Stress/risk code merged (#727 trading, #733 kill-switch failure tests).",
        [_item("risk-method-review", "independent_reviewer", _REVIEW),
         _item("stress-scenario-acceptance", "owner_signoff", _OWNER)]),
    386: _issue(
        "[Advanced platform] Global market calendar",
        "Calendar modules merged (#728 expansion); calendar data is keyless/unlicensed.",
        [_item("licensed-calendar-data", "vendor_licence", _LICENCE),
         _item("calendar-acceptance", "owner_signoff", _OWNER)]),
    384: _issue(
        "[Platform hardening] Deployment control centre",
        "Deployment/ops code merged (#726 ops, #740 release).",
        [_item("production-deployment-record", "deployment", _DEPLOY),
         _item("deployment-process-signoff", "owner_signoff", _OWNER)]),
    383: _issue(
        "[Platform hardening] Compliance and surveillance",
        "Compliance/surveillance code merged (#743 security, #728 expansion).",
        [_item("compliance-review", "independent_reviewer", _REVIEW),
         _item("compliance-acceptance", "owner_signoff", _OWNER)]),
    382: _issue(
        "[Platform hardening] Capital allocation controls",
        "Capital/risk controls merged (#727 trading, #733 kill-switch).",
        [_item("risk-limit-signoff", "owner_signoff", _OWNER),
         _item("capital-controls-review", "independent_reviewer", _REVIEW)]),
    381: _issue(
        "[Platform hardening] Strategy lifecycle management",
        "Strategy lifecycle code merged (#728, #747).",
        [_item("lifecycle-acceptance", "owner_signoff", _OWNER),
         _item("strategy-governance-review", "independent_reviewer", _REVIEW)]),
    380: _issue(
        "[Platform hardening] Security verification",
        "Security hardening merged (#722, #743, unwrap-to-zero rounds, #736 attestation). Internal review found 0 new Critical/High; that is not an external review.",
        [_item("external-security-review", "independent_reviewer", _REVIEW),
         _item("security-acceptance", "owner_signoff", _OWNER)]),
    379: _issue(
        "[Platform hardening] Disaster recovery automation",
        "DR automation merged (#731 drill, #734 restore guards, #737 relay/DR CI); drills so far are single-host.",
        [_item("two-machine-dr-drill", "independent_host", _HOST),
         _item("dr-acceptance", "owner_signoff", _OWNER)]),
    378: _issue(
        "[Platform hardening] Time synchronization and event ordering",
        "Clock/ordering code merged (#729 network, #738 convergence).",
        [_item("multi-host-clock-evidence", "independent_host", _HOST),
         _item("ordering-acceptance", "owner_signoff", _OWNER)]),
    377: _issue(
        "[Platform hardening] Data quality engine",
        "Data-quality code merged (#739 keyless stream validation, USDT!=USD); feeds remain licensed:false.",
        [_item("licensed-feed-validation", "vendor_licence", _LICENCE),
         _item("data-quality-acceptance", "owner_signoff", _OWNER)]),
    374: _issue(
        "[Platform hardening] Secrets and key management",
        "Secrets/key code merged (#722 security, #743); no real KMS/HSM provisioned.",
        [_item("kms-provisioning-record", "deployment", _DEPLOY),
         _item("key-management-review", "independent_reviewer", _REVIEW)]),
    373: _issue(
        "[Platform hardening] Identity and access management",
        "IAM code merged (#728 expansion, #743 security); no real IdP connected.",
        [_item("idp-deployment-record", "deployment", _DEPLOY),
         _item("iam-review", "independent_reviewer", _REVIEW),
         _item("iam-acceptance", "owner_signoff", _OWNER)]),
    371: _issue(
        "[Integration] Independent recovery and release signoff",
        "Recovery/release code merged (#731/#734 DR, #740 release, #749 inventory).",
        [_item("independent-recovery-run", "independent_host", _HOST),
         _item("release-review", "independent_reviewer", _REVIEW),
         _item("release-signoff", "owner_signoff", _OWNER)]),
    370: _issue(
        "[Integration] Paper execution realism",
        "Paper execution/ledger code merged (paper rounds, #727 trading); no real broker paper-account reconciliation yet.",
        [_item("broker-paper-data-rights", "vendor_licence", _LICENCE),
         _item("paper-realism-acceptance", "owner_signoff", _OWNER)]),
    369: _issue(
        "[Integration] Model OOS and independent risk approval",
        "Model/OOS code merged (#730 AI, #732, #744); internal results only.",
        [_item("independent-risk-approval", "independent_reviewer", _REVIEW),
         _item("model-acceptance", "owner_signoff", _OWNER)]),
    366: _issue(
        "[Integration] P2P network acceptance evidence",
        "P2P acceptance harness/checkers merged (#724, #729, #738, #741); evidence so far is same-host/overlay.",
        [_item("independent-host-p2p-evidence", "independent_host", _HOST)]),
    348: _issue(
        "Release execution: verify and close 17 remaining gates across all workstreams",
        "Gate inventory/checkers merged (#740 release, #749 inventory); gates stand at 3 Implemented / 14 Partial / 3 Remaining (T06/T09/T20).",
        [_item("gate-host-evidence", "independent_host", _HOST),
         _item("gate-reviewer-evidence", "independent_reviewer", _REVIEW),
         _item("gate-vendor-evidence", "vendor_licence", _LICENCE),
         _item("release-gate-signoff", "owner_signoff", _OWNER)]),
    323: _issue(
        "Independent cryptography review commission",
        "Crypto hardening merged (#722, #736 attestation separator, #743); internal review is not a commissioned external review.",
        [_item("commissioned-crypto-review", "independent_reviewer", _REVIEW)]),
}

_PLACEHOLDER = re.compile(
    r"(?i)\b(todo|tbd|placeholder|example|sample|dummy|lorem|unsigned|"
    r"draft|pending|not[- ]yet|xxx+|changeme|fill[- ]in)\b|<[^>]+>")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")


def _is_placeholder(value: object) -> bool:
    return not isinstance(value, str) or not value.strip() or bool(
        _PLACEHOLDER.search(value))


def _parse_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _validate_item(item: dict, evidence: object, today: date) -> list[str]:
    """Return rejection reasons for one evidence item ([] = valid)."""
    if not isinstance(evidence, dict):
        return ["evidence_missing_or_not_an_object"]
    errors: list[str] = []
    if evidence.get("evidence_type") != item["evidence_type"]:
        errors.append("evidence_type_mismatch")
    if evidence.get("signed") is not True:
        errors.append("unsigned")
    if evidence.get("live_trading_authorized") is True:
        errors.append("live_trading_claim_rejected_paper_only")
    signer = evidence.get("signer")
    if not isinstance(signer, dict) or _is_placeholder(signer.get("name")):
        errors.append("signer_name_missing_or_placeholder")
        signer = signer if isinstance(signer, dict) else {}
    signed_on = _parse_date(evidence.get("signed_on"))
    if signed_on is None:
        errors.append("signed_on_missing_or_invalid")
    elif signed_on > today:
        errors.append("signed_on_in_future")
    if _is_placeholder(evidence.get("statement")) or len(
            str(evidence.get("statement", "")).strip()) < 20:
        errors.append("statement_missing_placeholder_or_too_short")
    artifact = evidence.get("artifact")
    if not isinstance(artifact, dict):
        errors.append("artifact_missing")
        artifact = {}
    uri = artifact.get("uri")
    if _is_placeholder(uri) or "example." in str(uri) or str(
            uri).endswith(".invalid"):
        errors.append("artifact_uri_missing_or_placeholder")
    digest = artifact.get("sha256")
    if not isinstance(digest, str) or not _SHA256.match(digest) or len(
            set(digest)) == 1:
        errors.append("artifact_sha256_missing_or_placeholder")

    kind = item["evidence_type"]
    if kind == "independent_host":
        hosts = evidence.get("machine_id_sha256")
        if evidence.get("independent_hosts_verified") is not True:
            errors.append("independent_hosts_not_verified")
        if evidence.get("same_host") is not False:
            errors.append("same_host_not_excluded")
        if evidence.get("overlay_only") is not False:
            errors.append("overlay_only_not_excluded")
        if (not isinstance(hosts, list) or len(hosts) < 2
                or len(set(hosts)) != len(hosts)
                or any(not isinstance(h, str) or not _SHA256.match(h)
                       or len(set(h)) == 1 for h in hosts)):
            errors.append("need_two_distinct_machine_id_hashes")
    elif kind == "independent_reviewer":
        if _is_placeholder(signer.get("org")):
            errors.append("reviewer_org_missing_or_placeholder")
        if evidence.get("independence_attested") is not True:
            errors.append("independence_not_attested")
        if signer.get("role") in ("owner", "author", "self"):
            errors.append("reviewer_not_independent_of_owner_or_authors")
    elif kind == "vendor_licence":
        if evidence.get("licensed") is not True:
            errors.append("not_licensed_keyless_or_unlicensed_rejected")
        if _is_placeholder(evidence.get("vendor")):
            errors.append("vendor_missing_or_placeholder")
        if _is_placeholder(evidence.get("licence_reference")):
            errors.append("licence_reference_missing_or_placeholder")
        uses = evidence.get("permitted_uses")
        if (not isinstance(uses, list) or not uses
                or any(_is_placeholder(u) for u in uses)):
            errors.append("permitted_uses_missing_or_placeholder")
        expires = _parse_date(evidence.get("expires_on"))
        if expires is None:
            errors.append("expires_on_missing_or_invalid")
        elif expires < today:
            errors.append("licence_expired")
    elif kind == "owner_signoff":
        if signer.get("role") != "owner":
            errors.append("signer_role_must_be_owner")
    elif kind == "deployment":
        if _is_placeholder(evidence.get("environment")):
            errors.append("environment_missing_or_placeholder")
        commit = evidence.get("deployed_commit")
        if not isinstance(commit, str) or not _COMMIT.match(commit):
            errors.append("deployed_commit_missing_or_invalid")
    return errors


def evaluate_issue(number: int, evidence_dir: Path,
                   today: date | None = None) -> dict:
    """Evaluate one registry issue against ``<evidence_dir>/<number>.json``."""
    today = today or date.today()
    spec = REGISTRY[number]
    path = evidence_dir / f"{number}.json"
    result = {
        "issue": number,
        "title": spec["title"],
        "merged_code_summary": spec["merged_code_summary"],
        "close_ready": False,
        "satisfied_items": [],
        "missing_items": [],
        "evidence_file": str(path) if path.is_file() else None,
        "live_trading_authorized": False,
    }
    document: dict = {}
    file_errors: list[str] = []
    if path.is_file():
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            file_errors.append(f"evidence_file_unreadable: {exc}")
            document = {}
        if not isinstance(document, dict):
            file_errors.append("evidence_file_not_a_json_object")
            document = {}
        else:
            if document.get("schema") != SCHEMA:
                file_errors.append("schema_mismatch")
            if document.get("issue") != number:
                file_errors.append("issue_number_mismatch")
            if document.get("live_trading_authorized") is True:
                file_errors.append(
                    "live_trading_claim_rejected_paper_only")
    items_evidence = document.get("items")
    if not isinstance(items_evidence, dict):
        items_evidence = {}
        if path.is_file() and not file_errors:
            file_errors.append("items_missing_or_not_an_object")
    known = {item["id"] for item in spec["items"]}
    for unknown in sorted(set(items_evidence) - known):
        file_errors.append(f"unknown_evidence_item: {unknown}")
    for item in spec["items"]:
        reasons = list(file_errors)
        if item["id"] not in items_evidence:
            reasons.append("evidence_missing")
        else:
            reasons.extend(_validate_item(
                item, items_evidence[item["id"]], today))
        if reasons:
            result["missing_items"].append({
                "id": item["id"],
                "evidence_type": item["evidence_type"],
                "description": item["description"],
                "reasons": sorted(set(reasons)),
            })
        else:
            result["satisfied_items"].append(item["id"])
    result["close_ready"] = not result["missing_items"]
    return result


def scan(evidence_dir: Path, issues: list[int] | None = None,
         today: date | None = None) -> dict:
    numbers = sorted(issues) if issues else sorted(REGISTRY)
    results = [evaluate_issue(n, evidence_dir, today) for n in numbers]
    unrecognized: list[str] = []
    if evidence_dir.is_dir():
        for path in sorted(evidence_dir.iterdir()):
            if path.name == "README.md":
                continue
            stem = path.stem
            if not (path.suffix == ".json" and stem.isdigit()
                    and int(stem) in REGISTRY):
                unrecognized.append(path.name)
    ready = [r["issue"] for r in results if r["close_ready"]]
    return {
        "schema": "osiris.issue-close-readiness.v1",
        "evidence_dir": str(evidence_dir),
        "live_trading_authorized": False,
        "issues_total": len(results),
        "close_ready_count": len(ready),
        "close_ready_issues": ready,
        "unrecognized_files": unrecognized,
        "issues": results,
    }


def draft_close_comment(result: dict) -> str:
    lines = [
        f"<!-- DRAFT close comment for #{result['issue']} — prepared by "
        "scripts/issue_close_readiness.py. Human review required; this "
        "tool never posts or closes anything. -->",
        "",
        f"Closing #{result['issue']}: {result['title']}",
        "",
        f"Merged code: {result['merged_code_summary']}",
        "",
        "External acceptance evidence now on file "
        f"(`{result['evidence_file']}`) satisfies every remaining item:",
    ]
    spec_items = {i["id"]: i for i in REGISTRY[result["issue"]]["items"]}
    for item_id in result["satisfied_items"]:
        item = spec_items[item_id]
        lines.append(
            f"- `{item_id}` ({item['evidence_type']}): {item['description']}")
    lines += [
        "",
        "PAPER-ONLY remains in force (`live_trading_authorized=false`); "
        "closing this issue authorizes no live trading.",
        "",
    ]
    return "\n".join(lines)


def prepare_close_comments(report: dict, out_dir: Path) -> list[Path]:
    """Write draft comments for close-ready issues only. Never posts."""
    written: list[Path] = []
    ready = [r for r in report["issues"] if r["close_ready"]]
    if not ready:
        return written
    out_dir.mkdir(parents=True, exist_ok=True)
    for result in ready:
        path = out_dir / f"{result['issue']}-close-comment.md"
        path.write_text(draft_close_comment(result), encoding="utf-8")
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", default=None,
                        help="directory holding <issue>.json evidence "
                             f"(default: {DEFAULT_EVIDENCE_DIR})")
    parser.add_argument("--issue", type=int, action="append", default=None,
                        help="only evaluate this issue (repeatable)")
    parser.add_argument("--json", action="store_true",
                        help="emit the full report as JSON")
    parser.add_argument("--prepare-close-comments", metavar="DIR",
                        default=None,
                        help="write draft close comments for close-ready "
                             "issues into DIR (never posts/closes)")
    parser.add_argument("--require-ready", action="store_true",
                        help="exit 1 unless at least one selected issue "
                             "is close-ready")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 if any evidence file is invalid or "
                             "unrecognized")
    args = parser.parse_args(argv)

    if args.issue:
        unknown = [n for n in args.issue if n not in REGISTRY]
        if unknown:
            print(f"unknown issue(s) not in registry: {unknown}",
                  file=sys.stderr)
            return 2
    if args.evidence_dir is not None:
        evidence_dir = Path(args.evidence_dir)
        if not evidence_dir.is_dir():
            print(f"evidence directory does not exist: {evidence_dir}",
                  file=sys.stderr)
            return 2
    else:
        evidence_dir = DEFAULT_EVIDENCE_DIR

    report = scan(evidence_dir, args.issue)
    if args.prepare_close_comments:
        try:
            written = prepare_close_comments(
                report, Path(args.prepare_close_comments))
        except OSError as exc:
            print(f"cannot write close comments: {exc}", file=sys.stderr)
            return 2
        report["draft_close_comments_written"] = [str(p) for p in written]

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for result in report["issues"]:
            state = "CLOSE-READY" if result["close_ready"] else "not ready"
            print(f"#{result['issue']} [{state}] {result['title']}")
            for missing in result["missing_items"]:
                print(f"    missing {missing['id']} "
                      f"({missing['evidence_type']}): "
                      f"{', '.join(missing['reasons'])}")
        for name in report["unrecognized_files"]:
            print(f"unrecognized evidence file ignored: {name}")
        print(f"close-ready: {report['close_ready_count']}/"
              f"{report['issues_total']} "
              f"(live_trading_authorized=false)")
        for path in report.get("draft_close_comments_written", []):
            print(f"draft close comment written: {path}")

    if args.require_ready and report["close_ready_count"] == 0:
        return 1
    if args.strict:
        invalid = bool(report["unrecognized_files"]) or any(
            reason != "evidence_missing"
            for result in report["issues"]
            for missing in result["missing_items"]
            for reason in missing["reasons"])
        if invalid:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
