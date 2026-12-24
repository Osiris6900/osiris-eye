import hashlib
import tempfile
import unittest
from pathlib import Path
from check_nine_workstreams_evidence import WORKSTREAMS, evaluate


def distinct_entries(root: Path) -> dict:
    """One non-empty, byte-distinct artifact per workstream."""
    entries = {}
    for name, issue in WORKSTREAMS.items():
        payload = f"evidence for {name} (#{issue})".encode()
        (root / f"{name}.txt").write_bytes(payload)
        entries[name] = {"issue": issue, "artifact": f"{name}.txt",
                         "sha256": hashlib.sha256(payload).hexdigest(),
                         "reviewed": True}
    return entries


class NineWorkstreamTests(unittest.TestCase):
    def test_empty_manifest_blocked(self):
        self.assertEqual(evaluate({}, Path("."))["status"], "blocked")
    def test_missing_workstream_blocked(self):
        self.assertIn("missing_or_extra_workstreams", evaluate({
            "commit_sha": "a" * 40, "workstreams": {}}, Path("."))["failures"])
    def test_valid_digests_do_not_claim_independent_acceptance(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            entries = distinct_entries(root)
            result = evaluate({"commit_sha": "a" * 40, "workstreams": entries}, root)
            self.assertEqual(result["status"], "evidence_present_not_independently_verified")
            self.assertFalse(result["live_trading_authorized"])
            self.assertFalse(result["independent_acceptance_verified"])
    def test_one_artifact_cannot_satisfy_all_workstreams(self):
        # Regression: a single shared file previously passed all nine gates.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "evidence.txt").write_text("fixture")
            digest = hashlib.sha256(b"fixture").hexdigest()
            entries = {k: {"issue": issue, "artifact": "evidence.txt",
                           "sha256": digest, "reviewed": True}
                       for k, issue in WORKSTREAMS.items()}
            result = evaluate({"commit_sha": "a" * 40, "workstreams": entries}, root)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("paper_account:artifact_reused", result["failures"])
    def test_byte_identical_copies_under_other_names_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            entries = distinct_entries(root)
            payload = (root / "dashboard.txt").read_bytes()
            (root / "copy.txt").write_bytes(payload)
            entries["paper_account"]["artifact"] = "copy.txt"
            entries["paper_account"]["sha256"] = hashlib.sha256(payload).hexdigest()
            result = evaluate({"commit_sha": "a" * 40, "workstreams": entries}, root)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("paper_account:artifact_digest_reused", result["failures"])
    def test_empty_artifact_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            entries = distinct_entries(root)
            (root / "dashboard.txt").write_bytes(b"")
            entries["dashboard"]["sha256"] = hashlib.sha256(b"").hexdigest()
            result = evaluate({"commit_sha": "a" * 40, "workstreams": entries}, root)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("dashboard:artifact_unavailable", result["failures"])
    def test_symlinked_parent_directory_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            entries = distinct_entries(root)
            actual = root / "actual"
            actual.mkdir()
            payload = b"evidence behind a symlinked directory"
            (actual / "dashboard.txt").write_bytes(payload)
            (root / "linked").symlink_to(actual, target_is_directory=True)
            entries["dashboard"]["artifact"] = "linked/dashboard.txt"
            entries["dashboard"]["sha256"] = hashlib.sha256(payload).hexdigest()
            result = evaluate({"commit_sha": "a" * 40, "workstreams": entries}, root)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("dashboard:artifact_unavailable", result["failures"])
    def test_traversal_rejected(self):
        entries = {k: {"issue": issue, "artifact": "../secret",
                       "sha256": "a" * 64, "reviewed": True}
                   for k, issue in WORKSTREAMS.items()}
        result = evaluate({"commit_sha": "a" * 40, "workstreams": entries}, Path("."))
        self.assertIn("dashboard:invalid_artifact_reference", result["failures"])
    def test_unreviewed_blocked(self):
        entries = {k: {"issue": issue, "artifact": "missing",
                       "sha256": "a" * 64, "reviewed": False}
                   for k, issue in WORKSTREAMS.items()}
        result = evaluate({"commit_sha": "a" * 40, "workstreams": entries}, Path("."))
        self.assertIn("dashboard:review_pending", result["failures"])



class DuplicateKeyBoundedReadTests(unittest.TestCase):
    def test_duplicate_key_and_oversize_evidence_rejected(self):
        import tempfile
        from pathlib import Path
        import check_nine_workstreams_evidence as checker
        with tempfile.TemporaryDirectory() as tmp:
            dup = Path(tmp) / "dup.json"
            dup.write_text('{"passed": false, "passed": true}')
            with self.assertRaises(ValueError):
                checker._load_evidence(dup)
            nan = Path(tmp) / "nan.json"
            nan.write_text('{"value": NaN}')
            with self.assertRaises(ValueError):
                checker._load_evidence(nan)
            big = Path(tmp) / "big.json"
            big.write_bytes(b" " * (checker.MAX_EVIDENCE_BYTES + 1))
            with self.assertRaises(ValueError):
                checker._load_evidence(big)

if __name__ == "__main__":
    unittest.main()
