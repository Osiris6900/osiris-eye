import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from research_experiment_lineage import (
    PersistentExperimentRegistry, check_training_serving_parity,
    make_provenance_attestation, point_in_time_join, register_experiments,
    verify_commit_in_repo, verify_provenance_attestation)


def experiment(eid="a", start=0, end=100):
    return {"experiment_id": eid, "commit_sha": "a" * 40,
            "dataset_sha256": "b" * 64, "parameters": {"lookback": 10},
            "window_start_ms": start, "window_end_ms": end}


class RegistryTests(unittest.TestCase):
    def test_non_string_parameter_keys_rejected(self):
        for parameters in ({1: "value"}, {"nested": {1: "value"}}):
            e = experiment()
            e["parameters"] = parameters
            self.assertEqual(register_experiments([e])["reason"], "invalid_parameters")

    def test_deep_or_recursive_parameters_rejected(self):
        deep = {}
        for _ in range(40):
            deep = {"nested": deep}
        recursive = {}
        recursive["loop"] = recursive
        for parameters in (deep, recursive):
            e = experiment()
            e["parameters"] = parameters
            self.assertEqual(register_experiments([e])["reason"], "invalid_parameters")

    def test_fingerprint_deterministic(self):
        a = register_experiments([experiment()])
        b = register_experiments([experiment()])
        self.assertEqual(a, b)
        self.assertFalse(a["model_approved"])
    def test_duplicate_id_fails(self):
        self.assertEqual(register_experiments([experiment(), experiment()])["status"], "rejected")
    def test_same_inputs_different_id_fails(self):
        self.assertEqual(register_experiments([experiment("a"), experiment("b")])["reason"],
                         "duplicate_experiment_fingerprint")
    def test_distinct_window(self):
        self.assertEqual(register_experiments([experiment("a"), experiment("b", 100, 200)])["status"],
                         "registered_in_memory")
    def test_invalid_window(self):
        self.assertEqual(register_experiments([experiment(end=0)])["reason"],
                         "invalid_experiment_window")
    def test_invalid_hash(self):
        e = experiment()
        e["dataset_sha256"] = "bad"
        self.assertEqual(register_experiments([e])["status"], "rejected")


class Phase2Tests(unittest.TestCase):
    def test_persistent_registry_survives_restart_and_rejects_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "registry.jsonl"
            first = PersistentExperimentRegistry(path).register([experiment("a")])
            self.assertEqual(first["status"], "registered_persistent")
            self.assertFalse(first["model_approved"])
            restarted = PersistentExperimentRegistry(path)
            self.assertEqual([r["experiment_id"] for r in restarted.list()], ["a"])
            self.assertEqual(restarted.register([experiment("a")])["reason"],
                             "duplicate_experiment_id")
            # Same inputs under a new ID is still a duplicate fingerprint.
            self.assertEqual(restarted.register([experiment("b")])["reason"],
                             "duplicate_experiment_fingerprint")
            ok = restarted.register([experiment("b", 100, 200)])
            self.assertEqual(ok["registry_size"], 2)
            self.assertNotEqual(ok["registry_head_hash"],
                                first["registry_head_hash"])

    def test_persistent_registry_tamper_and_corruption_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "registry.jsonl"
            PersistentExperimentRegistry(path).register(
                [experiment("a"), experiment("b", 100, 200)])
            lines = path.read_text().splitlines()
            entry = json.loads(lines[0])
            entry["experiment"]["parameters"] = {"lookback": 999}
            path.write_text(json.dumps(entry) + "\n" + lines[1] + "\n")
            with self.assertRaises(ValueError):
                PersistentExperimentRegistry(path)
            path.write_text(lines[1] + "\n" + lines[0] + "\n")  # reordered
            with self.assertRaises(ValueError):
                PersistentExperimentRegistry(path)
            path.write_text(lines[0] + "\n{truncated")
            with self.assertRaises(ValueError):
                PersistentExperimentRegistry(path)

    def test_verified_source_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t",
                            "-c", "user.name=t", "commit", "-q",
                            "--allow-empty", "-m", "x"], check=True)
            sha = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"]).decode().strip()
            self.assertTrue(verify_commit_in_repo(sha, repo))
            self.assertFalse(verify_commit_in_repo("a" * 40, repo))
            self.assertFalse(verify_commit_in_repo(sha, repo / "missing"))
            self.assertFalse(verify_commit_in_repo(sha + ";rm", repo))
            good = experiment("a")
            good["commit_sha"] = sha
            out = register_experiments([good], repo_path=repo,
                                       require_verified_commits=True)
            self.assertTrue(out["source_commits_verified"])
            bad = register_experiments([experiment("a")], repo_path=repo,
                                       require_verified_commits=True)
            self.assertEqual(bad["reason"], "source_commit_unverified")
            # Default path stays honest: not verified, not claimed.
            plain = register_experiments([experiment("a")])
            self.assertFalse(plain["source_commits_verified"])

    def test_hmac_provenance_attestation(self):
        key = b"k" * 32
        att = make_provenance_attestation("b" * 64, "vendor-feed", 123, key)
        self.assertTrue(verify_provenance_attestation(att, "b" * 64, key))
        self.assertFalse(verify_provenance_attestation(att, "c" * 64, key))
        forged = {**att, "source": "other"}
        self.assertFalse(verify_provenance_attestation(forged, "b" * 64, key))
        with self.assertRaises(ValueError):
            make_provenance_attestation("b" * 64, "s", 1, b"short")
        out = register_experiments([experiment("a")], provenance_key=key,
                                   provenance_attestations={"a": att})
        self.assertTrue(out["dataset_provenance_hmac_verified"])
        self.assertFalse(out["dataset_independently_verified"])
        missing = register_experiments([experiment("a")], provenance_key=key,
                                       provenance_attestations={})
        self.assertEqual(missing["reason"], "dataset_provenance_unverified")

    def test_point_in_time_join_rejects_lookahead(self):
        decisions = [{"entity_id": "AAA", "decision_time_ms": 1000}]
        features = [
            {"entity_id": "AAA", "feature": "close", "event_time_ms": 900,
             "available_at_ms": 950, "value": 10.0},
            # Revised value only available after the decision: must not leak.
            {"entity_id": "AAA", "feature": "close", "event_time_ms": 900,
             "available_at_ms": 1100, "value": 99.0},
        ]
        out = point_in_time_join(decisions, features)
        self.assertEqual(out["status"], "joined")
        self.assertEqual(out["rows"][0]["features"]["close"]["value"], 10.0)
        only_future = point_in_time_join(decisions, features[1:])
        self.assertEqual(only_future["reason"], "missing_point_in_time_feature")
        stale = point_in_time_join(decisions, features[:1], max_age_ms=50)
        self.assertEqual(stale["reason"], "stale_point_in_time_feature")
        ambiguous = point_in_time_join(decisions, features[:1] + [
            {**features[0], "value": 11.0}])
        self.assertEqual(ambiguous["reason"], "ambiguous_point_in_time_feature")
        impossible = point_in_time_join(decisions, [
            {**features[0], "available_at_ms": 800}])
        self.assertEqual(impossible["reason"], "invalid_feature_row")

    def test_training_serving_parity(self):
        schema = [{"name": "close", "dtype": "float64",
                   "transform_version": "v1"},
                  {"name": "volume", "dtype": "int64",
                   "transform_version": "v2"}]
        out = check_training_serving_parity(schema, [dict(f) for f in schema])
        self.assertTrue(out["parity"])
        for mutated in (list(reversed(schema)),
                        [{**schema[0], "dtype": "float32"}, schema[1]],
                        [{**schema[0], "transform_version": "v9"}, schema[1]],
                        schema[:1]):
            bad = check_training_serving_parity(schema, mutated)
            self.assertFalse(bad["parity"])
            self.assertEqual(bad["reason"],
                             "training_serving_schema_mismatch")


if __name__ == "__main__":
    unittest.main()
