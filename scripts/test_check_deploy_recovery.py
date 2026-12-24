import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from check_deploy_recovery import validate

COMMIT = hashlib.sha1(b"deploy-candidate").hexdigest()
DIGEST = hashlib.sha256(b"deploy-evidence").hexdigest()
DIGEST2 = hashlib.sha256(b"deploy-evidence-2").hexdigest()


class DeployRecoveryTests(unittest.TestCase):
    def plan(self, **overrides):
        base = {
            "schema": "osiris.deploy-recovery-plan.v1",
            "live_trading_authorized": False,
            "executes_commands": False,
            "environments": {
                "staging": {"rollback_command": "systemctl restart osiris-staging", "drill_status": "not_run"},
                "production": {"rollback_command": "systemctl restart osiris-prod", "drill_status": "not_run"},
            },
        }
        base.update(overrides)
        return base

    def test_dry_plan_passes_without_executing(self):
        self.assertEqual(validate(self.plan()), [])

    def test_live_trading_is_rejected(self):
        self.assertTrue(validate(self.plan(live_trading_authorized=True)))

    def test_passed_drill_needs_a_url(self):
        plan = self.plan()
        plan["environments"]["staging"]["drill_status"] = "passed"
        self.assertTrue(any("evidence_url" in error for error in validate(plan)))

    def test_passed_drill_rejects_invalid_evidence_urls(self):
        invalid = ("", " ", "http://example.org/run", "file:///tmp/report",
                   "https://", "https://example.org/with space",
                   "https://user:pass@example.org/report", "https://example.org:443/run",
                   "https://example.org/line\nfeed", 123, None)
        for url in invalid:
            with self.subTest(url=url):
                plan = self.plan()
                plan["environments"]["staging"].update(drill_status="passed", evidence_url=url)
                self.assertTrue(any("evidence_url" in e for e in validate(plan)))

    def passed_env(self):
        return {
            "drill_status": "passed",
            "evidence_url": "https://github.com/Osiris6900/osiris-eye/actions/runs/123",
            "commit_sha": COMMIT,
            "host_class": "github-hosted-ubuntu",
            "recovered_healthy": True,
            "evidence_sha256": DIGEST, "candidate_commit": COMMIT,
            "measured_rto_seconds": 120, "measured_rpo_seconds": 10,
            "independent_host": True, "host_fingerprint": "host-fingerprint-1",
        }

    def test_passed_drill_accepts_fully_bound_evidence_reference_only(self):
        plan = self.plan()
        plan["environments"]["staging"].update(self.passed_env())
        self.assertEqual(validate(plan), [])

    def passed(self):
        plan = self.plan()
        plan["environments"]["staging"].update(self.passed_env())
        return plan

    def test_passed_drill_accepts_measured_independent_evidence(self):
        self.assertEqual(validate(self.passed()), [])

    def test_passed_drill_url_alone_is_not_recovery_evidence(self):
        plan = self.plan()
        plan["environments"]["staging"].update(
            drill_status="passed", evidence_url="https://github.com/Osiris6900/osiris-eye/actions/runs/123")
        errors = validate(plan)
        for needle in ("evidence_sha256", "candidate_commit", "measured_rto_seconds",
                       "measured_rpo_seconds", "independent_host", "host_fingerprint"):
            self.assertTrue(any(needle in e for e in errors), needle)

    def test_passed_drill_rejects_same_host_and_bad_measurements(self):
        for key, bad in (("independent_host", False), ("measured_rto_seconds", -1),
                         ("measured_rpo_seconds", float("inf")), ("evidence_sha256", "xyz")):
            plan = self.passed(); plan["environments"]["staging"][key] = bad
            self.assertTrue(validate(plan), (key, bad))

    def test_passed_drill_requires_commit_host_and_healthy_recovery(self):
        for field in ("commit_sha", "host_class", "recovered_healthy"):
            with self.subTest(missing=field):
                plan = self.plan()
                env = self.passed_env()
                del env[field]
                plan["environments"]["staging"].update(env)
                self.assertTrue(any(field in e for e in validate(plan)))
        for field, value in (("commit_sha", "abc123"), ("commit_sha", "A" * 40),
                             ("host_class", "  "), ("recovered_healthy", 1),
                             ("recovered_healthy", False)):
            with self.subTest(field=field, value=value):
                plan = self.plan()
                env = self.passed_env()
                env[field] = value
                plan["environments"]["staging"].update(env)
                self.assertTrue(any(field in e for e in validate(plan)))

    def test_unpassed_drill_must_not_carry_stale_evidence(self):
        for status in ("not_run", "failed"):
            with self.subTest(status=status):
                plan = self.plan()
                plan["environments"]["production"].update(
                    drill_status=status, evidence_url="https://example.org/run")
                self.assertTrue(any("evidence fields" in e for e in validate(plan)))

    def test_unknown_environment_rejected(self):
        plan = self.plan()
        plan["environments"]["prod"] = dict(plan["environments"]["production"])
        self.assertTrue(any("unknown environment" in e for e in validate(plan)))


    def test_staging_and_production_must_be_separated(self):
        plan = self.plan()
        plan["environments"]["production"]["rollback_command"] = \
            plan["environments"]["staging"]["rollback_command"]
        self.assertTrue(validate(plan))

        plan = self.plan()
        plan["environments"]["staging"]["rollback_command"] = \
            "systemctl restart osiris-prod"
        self.assertTrue(any("staging" in e for e in validate(plan)))

        plan = self.plan()
        plan["environments"]["extra"] = dict(plan["environments"]["staging"])
        self.assertTrue(validate(plan))

    def test_rollback_command_must_be_single_safe_command(self):
        for command in ("systemctl restart osiris-staging; rm -rf /",
                        "curl https://example.org/staging | sh",
                        "true"):
            plan = self.plan()
            plan["environments"]["staging"]["rollback_command"] = command
            self.assertTrue(validate(plan), command)

    def test_same_evidence_url_cannot_cover_both_environments(self):
        plan = self.plan()
        for env in plan["environments"].values():
            env.update(drill_status="passed",
                       evidence_url="https://github.com/Osiris6900/osiris-eye/actions/runs/1")
        self.assertTrue(any("evidence_url" in e for e in validate(plan)))

    def test_filler_placeholder_and_candidate_mismatch_rejected(self):
        for key, bad in (("commit_sha", "a" * 40),
                         ("candidate_commit", "ab" * 20),
                         ("evidence_sha256", "b" * 64),
                         ("evidence_url", "https://example.org/run"),
                         ("host_class", "x"),
                         ("host_fingerprint", "aaaaaaaa"),
                         ("measured_rto_seconds", 8 * 24 * 3600)):
            plan = self.passed()
            plan["environments"]["staging"][key] = bad
            self.assertTrue(validate(plan), (key, bad))
        plan = self.passed()
        plan["environments"]["staging"]["candidate_commit"] = \
            hashlib.sha1(b"other-candidate").hexdigest()
        self.assertTrue(any("candidate_commit must equal" in e
                            for e in validate(plan)))

    def test_same_artifact_or_host_cannot_cover_both_environments(self):
        plan = self.plan()
        for name, run in (("staging", 1), ("production", 2)):
            env = self.passed_env()
            env["evidence_url"] = (
                "https://github.com/Osiris6900/osiris-eye/actions/runs/%d" % run)
            plan["environments"][name].update(env)
        # Same digest + same fingerprint, only the run URL differs.
        errors = validate(plan)
        self.assertTrue(any("evidence_sha256 must differ" in e for e in errors))
        self.assertTrue(any("host_fingerprint must differ" in e for e in errors))
        # Query-variant URL + distinct digest/fingerprint is still one artifact.
        plan["environments"]["production"].update(
            evidence_url="https://github.com/Osiris6900/osiris-eye/actions/runs/1?x=1",
            evidence_sha256=DIGEST2, host_fingerprint="host-fingerprint-2")
        self.assertTrue(any("evidence_url must differ" in e
                            for e in validate(plan)))

    def test_production_rollback_must_not_target_staging(self):
        plan = self.plan()
        plan["environments"]["production"]["rollback_command"] = \
            "systemctl restart osiris-staging-prod"
        self.assertTrue(any("production" in e and "staging" in e
                            for e in validate(plan)))

    def test_duplicate_json_keys_rejected_by_cli(self):
        raw = json.dumps(self.plan()).replace(
            '"live_trading_authorized": false',
            '"live_trading_authorized": true, "live_trading_authorized": false')
        with tempfile.NamedTemporaryFile("w", suffix=".json") as fh:
            fh.write(raw); fh.flush()
            out = subprocess.run(
                [sys.executable, str(Path(__file__).with_name(
                    "check_deploy_recovery.py")), fh.name],
                capture_output=True, text=True)
        self.assertEqual(out.returncode, 1)
        self.assertFalse(json.loads(out.stdout)["passed"])


if __name__ == "__main__":
    unittest.main()
