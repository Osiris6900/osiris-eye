#!/usr/bin/env python3
"""The stage binder stays single-runner and refuses a socketpair report."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

import bind_single_runner_receipt_manifest as binder
from check_cross_module_acceptance import validate
from osiris_api.receipt_intent_trace import ledger_correlation_id, paper_intent_id

URL = "https://github.com/Osiris6900/osiris-eye/actions/runs/123"
COMMIT = "a" * 40


def trace(event_id, order_state="filled"):
    message_id, recipient, envelope = "message-" + event_id, "recipient", "ab" * 32
    correlation = ledger_correlation_id(message_id, recipient, envelope)
    order_id = "receipt-paper-" + event_id
    status = "PAPER_INTENT_APPROVED" if order_state == "filled" else "BLOCKED_BY_RISK"
    body = {
        "schema": "osiris.receipt-intent-trace.v1",
        "event_id": event_id,
        "message_id": message_id,
        "recipient_peer_id": recipient,
        "envelope_sha256": envelope,
        "sender_peer_id": "sender",
        "paper_order_trace_id": order_id,
        "strategy_id": "synthetic-trace-v1",
        "observation_key": "synthetic:TEST:" + event_id,
        "side": "BUY",
        "quantity": "2",
        "price": "100",
        "fee": "1",
        "intent_status": status,
        "order_state": order_state,
        "ledger_correlation_id": correlation,
        "fingerprint": "cd" * 32,
        "live_execution": False,
        "broker_order_submitted": False,
    }
    body["paper_intent_id"] = paper_intent_id(
        event_id=event_id,
        ledger_correlation_id=correlation,
        paper_order_trace_id=order_id,
        strategy_id=body["strategy_id"],
        observation_key=body["observation_key"],
        side=body["side"],
        quantity=body["quantity"],
        price=body["price"],
        fee=body["fee"],
        intent_status=status,
        order_state=order_state,
    )
    return body


def report(traces):
    return {
        "schema": "osiris.local-receipt-paper-acceptance.v1",
        "passed": True,
        "scope": "two-local-rust-nodes-and-independent-local-python-processes",
        "live_execution": False,
        "broker_order_submitted": False,
        "release_gate_accepted": False,
        "independent_hosts_verified": False,
        "synthetic_market_and_strategy": True,
        "source": {"git_head": COMMIT},
        "traces": [
            {
                "schema": "osiris.receipt-paper-execution.v1",
                "intent_trace": item,
                "receipt": {"event_id": item["event_id"]},
            }
            for item in traces
        ],
    }


class BindManifestTests(unittest.TestCase):
    def test_two_filled_traces_match_the_stage_contract_without_accepting_t19(self):
        body = report([trace("a" * 64), trace("b" * 64)])
        raw = json.dumps(body).encode()
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            artifact = directory / "receipt-paper.json"
            artifact.write_bytes(raw)
            output = directory / "bound"
            completed = subprocess.run(
                [
                    sys.executable, str(binder.__file__),
                    "--artifact", str(artifact),
                    "--ci-run-url", URL,
                    "--output-dir", str(output),
                ],
                check=False, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            summary = json.loads(completed.stdout)
            self.assertFalse(summary["t19_gate_accepted"])
            self.assertEqual(summary["evidence_class"], "single-runner-local-rust-nodes")
            self.assertFalse(summary["independent_hosts_verified"])
            for index in (0, 1):
                manifest_path = output / f"trace-{index}" / "manifest.json"
                manifest = json.loads(manifest_path.read_text())
                self.assertEqual(validate(manifest, manifest_path.parent), [])
                self.assertFalse(manifest["t19_gate_accepted"])
                paper = json.loads((manifest_path.parent / "paper_execution.json").read_text())
                self.assertEqual(paper["input_receipt_id"], body["traces"][index]["intent_trace"]["ledger_correlation_id"])
                self.assertEqual(paper["output_receipt_id"], body["traces"][index]["intent_trace"]["paper_intent_id"])
                self.assertFalse(paper["live_execution_enabled"])
                self.assertTrue(paper["paper_fill_simulated"])

    def test_socketpair_report_and_missing_run_url_are_refused(self):
        socketpair = {
            "schema": "osiris.single-runner-receipt-intent.v1",
            "passed": True,
            "traces": [],
        }
        with tempfile.TemporaryDirectory() as folder:
            artifact = Path(folder) / "receipt-intent.json"
            artifact.write_bytes(json.dumps(socketpair).encode())
            completed = subprocess.run(
                [
                    sys.executable, str(binder.__file__),
                    "--artifact", str(artifact),
                    "--ci-run-url", URL,
                    "--output-dir", str(Path(folder) / "out"),
                ],
                check=False, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(completed.returncode, 1)
            self.assertFalse(json.loads(completed.stdout)["t19_gate_accepted"])
        body = report([trace("c" * 64), trace("d" * 64)])
        with self.assertRaises(binder.BindError):
            binder.bind_trace(body, body["traces"][0]["intent_trace"], ci_run_url="http://example", artifact_sha256="e" * 64)

    def test_forged_filled_trace_fields_are_refused(self):
        for changes in (
            {"intent_status": "BLOCKED_BY_RISK"},
            {"side": "HOLD"},
            {"event_id": "not-a-digest"},
            {"fingerprint": "short"},
            {"sender_peer_id": "recipient"},
            {"quantity": "1.2.3"},
            {"quantity": "0"},
        ):
            item = trace("a" * 64)
            item.update(changes)
            body = report([item, trace("b" * 64)])
            with self.subTest(changes=changes), self.assertRaises(binder.BindError):
                binder.bind_trace(body, item, ci_run_url=URL, artifact_sha256="e" * 64)

    def test_duplicate_trace_cannot_be_bound_twice(self):
        item = trace("a" * 64)
        body = report([item, item])
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(binder.BindError):
            binder.write_binding(
                body, [item, item], ci_run_url=URL, artifact_sha256="a" * 64,
                output_dir=Path(folder) / "out",
            )

    def _run_cli(self, artifact, output):
        return subprocess.run(
            [sys.executable, str(binder.__file__), "--artifact", str(artifact),
             "--ci-run-url", URL, "--output-dir", str(output)],
            check=False, capture_output=True, text=True, timeout=30)

    def test_duplicate_key_oversize_and_unreadable_artifact_refused(self):
        body = report([trace("a" * 64), trace("b" * 64)])
        # live_execution=true laundered by a second false key must refuse.
        raw = json.dumps(body).replace(
            '"live_execution": false',
            '"live_execution": true, "live_execution": false', 1)
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            artifact = directory / "receipt-paper.json"
            artifact.write_text(raw, encoding="utf-8")
            completed = self._run_cli(artifact, directory / "out")
            self.assertEqual(completed.returncode, 1, completed.stdout)
            self.assertFalse(json.loads(completed.stdout)["bound"])
            self.assertNotIn("Traceback", completed.stderr)

            body["padding"] = "x" * (5 * 1024 * 1024)
            artifact.write_text(json.dumps(body), encoding="utf-8")
            completed = self._run_cli(artifact, directory / "out2")
            self.assertEqual(completed.returncode, 1, completed.stdout)
            self.assertFalse(json.loads(completed.stdout)["bound"])

            artifact.write_text("[]", encoding="utf-8")
            completed = self._run_cli(artifact, directory / "out3")
            self.assertEqual(completed.returncode, 1, completed.stdout)
            self.assertFalse(json.loads(completed.stdout)["bound"])
            self.assertNotIn("Traceback", completed.stderr)

            completed = self._run_cli(directory / "missing.json",
                                      directory / "out4")
            self.assertEqual(completed.returncode, 1, completed.stdout)
            self.assertFalse(json.loads(completed.stdout)["bound"])
            self.assertNotIn("Traceback", completed.stderr)

    def test_blocked_intent_is_not_bound_as_a_fill(self):
        body = report([trace("e" * 64, order_state="not_submitted"), trace("f" * 64)])
        with self.assertRaises(binder.BindError):
            binder.write_binding(
                body,
                [item["intent_trace"] for item in body["traces"]],
                ci_run_url=URL,
                artifact_sha256="a" * 64,
                output_dir=Path(tempfile.mkdtemp()) / "empty-parent" / "out",
            )


if __name__ == "__main__":
    unittest.main()
