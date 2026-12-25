#!/usr/bin/env python3
"""Split a local Rust receipt-paper artifact into #182 stage files.

The operator passes the GitHub Actions run URL for the job that produced the
artifact. This script does not download CI, does not contact a broker, and
does not accept T19. A socketpair report is refused: it is a different
evidence class.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from check_cross_module_acceptance import STAGE_SCHEMA, STAGES, validate
from osiris_api.receipt_intent_trace import ledger_correlation_id, paper_intent_id

RUST_SCHEMA = "osiris.local-receipt-paper-acceptance.v1"
RUST_SCOPE = "two-local-rust-nodes-and-independent-local-python-processes"
TRACE_SCHEMA = "osiris.receipt-intent-trace.v1"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
RUN_URL = re.compile(r"^https://github\.com/Osiris6900/osiris-eye/actions/runs/[1-9][0-9]*$")
EVIDENCE_CLASS = "single-runner-local-rust-nodes"
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024


def _unique_object(pairs):
    # Duplicate JSON keys must not launder a failing field into a passing
    # one (json.loads silently keeps the last value).
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"non-finite JSON constant: {value}")


def _load_artifact(path):
    # Bounded read: never materialise an unbounded artifact. The exact
    # bytes are returned too, because the manifest binds their sha256.
    with open(path, "rb") as handle:
        raw = handle.read(MAX_ARTIFACT_BYTES + 1)
    if len(raw) > MAX_ARTIFACT_BYTES:
        raise ValueError("artifact file too large")
    report = json.loads(raw, object_pairs_hook=_unique_object,
                        parse_constant=_reject_constant)
    return raw, report


class BindError(ValueError):
    """The artifact cannot be split into a labelled single-runner manifest."""


def _require(condition, reason):
    if not condition:
        raise BindError(reason)


def _intent_ids(trace):
    return (
        ledger_correlation_id(
            trace["message_id"], trace["recipient_peer_id"], trace["envelope_sha256"]
        ),
        paper_intent_id(
            event_id=trace["event_id"],
            ledger_correlation_id=trace["ledger_correlation_id"],
            paper_order_trace_id=trace["paper_order_trace_id"],
            strategy_id=trace["strategy_id"],
            observation_key=trace["observation_key"],
            side=trace["side"],
            quantity=trace["quantity"],
            price=trace["price"],
            fee=trace["fee"],
            intent_status=trace["intent_status"],
            order_state=trace["order_state"],
        ),
    )


def require_rust_report(report):
    _require(isinstance(report, dict), "artifact must be a JSON object")
    if report.get("schema") == "osiris.single-runner-receipt-intent.v1":
        raise BindError("socketpair_report_refused")
    _require(report.get("schema") == RUST_SCHEMA, "local rust receipt-paper artifact required")


def bind_trace(report, trace, *, ci_run_url, artifact_sha256):
    """Return one manifest and three stage payloads for one receipt chain."""
    require_rust_report(report)
    _require(report.get("passed") is True, "artifact did not pass")
    _require(report.get("scope") == RUST_SCOPE, "unexpected evidence scope")
    _require(report.get("live_execution") is False, "live execution must be false")
    _require(report.get("broker_order_submitted") is False, "broker submission must be false")
    _require(report.get("release_gate_accepted") is False, "artifact must not accept a release gate")
    _require(report.get("independent_hosts_verified") is False, "independent hosts were not verified")
    _require(report.get("synthetic_market_and_strategy") is True, "synthetic scope required")
    commit = (report.get("source") or {}).get("git_head")
    _require(isinstance(commit, str) and SHA40.fullmatch(commit), "exact source git head required")
    _require(isinstance(ci_run_url, str) and RUN_URL.fullmatch(ci_run_url), "real Actions run URL required")
    _require(isinstance(artifact_sha256, str) and SHA256.fullmatch(artifact_sha256), "artifact sha256 required")
    _require(isinstance(trace, dict) and trace.get("schema") == TRACE_SCHEMA, "intent trace required")
    _require(trace.get("live_execution") is False and trace.get("broker_order_submitted") is False,
             "trace claims live execution")
    _require(trace.get("order_state") == "filled", "only a filled paper trace is bound")
    _require(trace.get("intent_status") == "PAPER_INTENT_APPROVED",
             "a filled trace must carry an approved paper intent")
    _require(trace.get("side") in ("BUY", "SELL"), "a filled trace must carry a traded side")
    for name in ("event_id", "envelope_sha256", "fingerprint",
                 "ledger_correlation_id", "paper_intent_id"):
        _require(isinstance(trace.get(name), str) and SHA256.fullmatch(trace[name]),
                 f"trace {name} must be a sha256 digest")
    for name in ("message_id", "recipient_peer_id", "sender_peer_id",
                 "paper_order_trace_id", "strategy_id", "observation_key"):
        _require(isinstance(trace.get(name), str) and trace[name].strip(),
                 f"trace {name} missing")
    _require(trace["sender_peer_id"] != trace["recipient_peer_id"],
             "receipt sender and recipient must differ")
    for name in ("quantity", "price", "fee"):
        value = trace.get(name)
        _require(isinstance(value, str) and value.count(".") <= 1
                 and all(char in "0123456789." for char in value)
                 and value not in ("", ".", "0" if name != "fee" else ""),
                 f"trace {name} must be a canonical amount")
    correlation, intent = _intent_ids(trace)
    _require(correlation == trace.get("ledger_correlation_id"), "ledger correlation id mismatch")
    _require(intent == trace.get("paper_intent_id"), "paper intent id mismatch")
    chain = (
        ("rust_p2p_receipt", None, trace["event_id"]),
        ("python_ledger_import", trace["event_id"], correlation),
        ("paper_execution", correlation, intent),
    )
    stages = {}
    payloads = {}
    for name, incoming, outgoing in chain:
        payload = {
            "schema": STAGE_SCHEMA,
            "stage": name,
            "commit_sha": commit,
            "ci_run_url": ci_run_url,
            "passed": True,
            "output_receipt_id": outgoing,
            "input_receipt_id": incoming,
            "live_execution_enabled": False,
            "broker_order_submitted": False,
            "mode": "paper_only",
            "paper_fill_simulated": name == "paper_execution",
            "evidence_class": EVIDENCE_CLASS,
            "independent_hosts_verified": False,
            "t19_gate_accepted": False,
        }
        raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
        payloads[name] = raw
        stages[name] = {
            "passed": True,
            "commit_sha": commit,
            "ci_run_url": ci_run_url,
            "artifact": name + ".json",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "output_receipt_id": outgoing,
            "input_receipt_id": incoming,
        }
    manifest = {
        "schema": "osiris.single-runner-cross-module-manifest.v1",
        "commit_sha": commit,
        "live_execution_enabled": False,
        "t19_gate_accepted": False,
        "evidence_class": EVIDENCE_CLASS,
        "independent_hosts_verified": False,
        "independent_review_verified": False,
        "source_artifact_sha256": artifact_sha256,
        "stages": stages,
    }
    _require(set(stages) == set(STAGES), "stage set drifted")
    return manifest, payloads


def write_binding(report, traces, *, ci_run_url, artifact_sha256, output_dir: Path):
    # The same receipt/intent bound twice is one trace, not two.
    identities = [
        (trace.get("event_id"), trace.get("paper_intent_id"))
        if isinstance(trace, dict) else None
        for trace in traces
    ]
    _require(len(set(identities)) == len(identities), "duplicate intent trace refused")
    if output_dir.exists() and any(output_dir.iterdir()):
        raise BindError("output directory is not empty")
    output_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for index, trace in enumerate(traces):
        manifest, payloads = bind_trace(
            report, trace, ci_run_url=ci_run_url, artifact_sha256=artifact_sha256,
        )
        folder = output_dir / f"trace-{index}"
        folder.mkdir()
        for name, raw in payloads.items():
            (folder / f"{name}.json").write_bytes(raw)
        (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        errors = validate(manifest, folder)
        if errors:
            raise BindError("stage contract failed: " + "; ".join(errors))
        written.append(str(folder / "manifest.json"))
    return written


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--ci-run-url", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        raw, report = _load_artifact(args.artifact)
        require_rust_report(report)
        traces = [
            item.get("intent_trace")
            for item in report.get("traces", [])
            if isinstance(item, dict)
        ]
        _require(isinstance(report.get("traces"), list) and len(traces) == 2, "two receipt traces required")
        paths = write_binding(
            report,
            traces,
            ci_run_url=args.ci_run_url,
            artifact_sha256=hashlib.sha256(raw).hexdigest(),
            output_dir=args.output_dir,
        )
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        print(json.dumps({
            "bound": False,
            "t19_gate_accepted": False,
            "error": str(exc),
        }))
        return 1
    print(json.dumps({
        "bound": True,
        "t19_gate_accepted": False,
        "evidence_class": EVIDENCE_CLASS,
        "independent_hosts_verified": False,
        "manifests": paths,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
