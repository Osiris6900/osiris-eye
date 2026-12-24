"""Offline unit tests for the release evidence preflight."""
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("release_gate", Path(__file__).with_name("check_release_evidence.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

SHA = hashlib.sha1(b"osiris-candidate").hexdigest()


def manifest():
    # Distinct, non-filler evidence per gate: one artifact reused for all
    # twenty gates is exactly the laundering the checker must reject.
    return {"candidate_commit": SHA, "gates": {
        gate: {"status": "passed", "candidate_commit": SHA,
               "evidence": [{
                   "url": "https://github.com/Osiris6900/osiris-eye/actions/runs/%d" % (1000 + i),
                   "sha256": hashlib.sha256(gate.encode()).hexdigest()}],
               **({"independent_reviewed": True} if gate in module.INDEPENDENT_REVIEW_GATES else {})}
        for i, gate in enumerate(module.GATES)
    }}


class ReleaseEvidenceTests(unittest.TestCase):
    def test_complete_manifest(self):
        result = module.evaluate(manifest())
        self.assertTrue(result["ready"])
        self.assertEqual(len(result["verified_gates"]), 20)
        self.assertFalse(result["independent_review_verified"])
        self.assertFalse(result["release_accepted"])
        self.assertFalse(result["live_trading_authorized"])

    def test_missing_gate_fails_closed(self):
        data = manifest()
        del data["gates"]["independent_crypto_audit"]
        self.assertFalse(module.evaluate(data)["ready"])

    def test_wrong_candidate_fails(self):
        data = manifest()
        data["gates"]["p2p_outage_load"]["candidate_commit"] = hashlib.sha1(b"other").hexdigest()
        self.assertFalse(module.evaluate(data)["ready"])

    def test_missing_digest_fails(self):
        data = manifest()
        del data["gates"]["authorized_market_data"]["evidence"][0]["sha256"]
        self.assertFalse(module.evaluate(data)["ready"])

    def test_independent_review_fails_when_missing(self):
        data = manifest()
        data["gates"]["dependency_security"]["independent_review_required"] = True
        self.assertFalse(module.evaluate(data)["ready"])

    def test_mandatory_reviews_cannot_be_disabled_or_omitted(self):
        for gate in ("independent_crypto_audit", "feed_entitlements", "model_lifecycle",
                     "strategy_oos_validation", "portfolio_risk", "compliance_signoff"):
            for requirement in (None, False):
                with self.subTest(gate=gate, requirement=requirement):
                    data = manifest()
                    item = data["gates"][gate]
                    del item["independent_reviewed"]
                    if requirement is not None:
                        item["independent_review_required"] = requirement
                    result = module.evaluate(data)
                    self.assertFalse(result["ready"])
                    self.assertNotIn(gate, result["verified_gates"])
                    self.assertIn(gate + ": independent review missing", result["errors"])

    def test_mandatory_review_requires_literal_true(self):
        for value in (False, None, 1, "true", [], {}):
            with self.subTest(value=value):
                data = manifest()
                data["gates"]["independent_crypto_audit"]["independent_reviewed"] = value
                self.assertFalse(module.evaluate(data)["ready"])

    def test_review_requirement_rejects_non_boolean_values(self):
        for value in (None, 0, "false", [], {}):
            with self.subTest(value=value):
                data = manifest()
                data["gates"]["dependency_security"]["independent_review_required"] = value
                self.assertFalse(module.evaluate(data)["ready"])

    def test_malformed_gate_names_fail_closed(self):
        data = manifest()
        data["gates"][1] = {}
        data["gates"][None] = {}
        self.assertFalse(module.evaluate(data)["ready"])

    def test_filler_and_placeholder_evidence_rejected(self):
        for mutate in (
                lambda d: d.update(candidate_commit="a" * 40),
                lambda d: d["gates"]["dependency_security"]["evidence"][0].update(sha256="ab" * 32),
                lambda d: d["gates"]["dependency_security"]["evidence"][0].update(
                    url="https://example.org/artifact.json"),
                lambda d: d["gates"]["dependency_security"]["evidence"][0].update(
                    url="https://user:pass@github.com/Osiris6900/osiris-eye"),
                lambda d: d.update(live_trading_authorized=True)):
            data = manifest(); mutate(data)
            self.assertFalse(module.evaluate(data)["ready"])

    def test_one_artifact_cannot_evidence_every_gate(self):
        data = manifest()
        shared = data["gates"]["dependency_security"]["evidence"][0]["sha256"]
        data["gates"]["ci_immutable_actions"]["evidence"][0]["sha256"] = shared
        result = module.evaluate(data)
        self.assertFalse(result["ready"])
        self.assertIn("ci_immutable_actions: evidence digest reused across gates",
                      result["errors"])

    def test_duplicate_json_keys_rejected_by_cli(self):
        raw = json.dumps(manifest())
        dup = raw.replace('"candidate_commit": "%s"' % SHA,
                          '"candidate_commit": "%s", "candidate_commit": "%s"'
                          % ("a" * 40, SHA), 1)
        with tempfile.NamedTemporaryFile("w", suffix=".json") as fh:
            fh.write(dup); fh.flush()
            out = subprocess.run(
                [sys.executable, str(Path(__file__).with_name(
                    "check_release_evidence.py")), fh.name],
                capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse(json.loads(out.stdout)["ready"])

    def test_bad_payload_fails(self):
        for data in ([], None, {"gates": []}):
            with self.subTest(data=data):
                result = module.evaluate(data)
                self.assertFalse(result["ready"])
                self.assertFalse(result["release_accepted"])
                self.assertFalse(result["live_trading_authorized"])


if __name__ == "__main__":
    unittest.main()
