"""Inventory rules for the release-gate status manifest."""
import copy
import hashlib
import json
import unittest
from pathlib import Path

import check_release_gate_status
from check_release_gate_status import (
    DOC_PATH,
    MANIFEST_PATH,
    ROOT,
    action_counts,
    advisory_inputs_match,
    collect_facts,
    discover_cargo_locks,
    is_shallow_repository,
    validate,
    validate_commit_bindings,
    validate_document,
    validate_evidence_paths,
)


class ReleaseGateInventoryTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.facts = collect_facts(ROOT)

    def test_checked_in_inventory_matches_worktree_and_doc(self):
        self.assertEqual(validate(self.manifest, self.facts), [])
        document = DOC_PATH.read_text(encoding="utf-8")
        self.assertEqual(validate_document(self.manifest, document), [])
        self.assertIn("5176eae8843a1e5144ac903f37843fe9bb46cdd9", document)

    def test_only_evidenced_rows_are_implemented(self):
        implemented = [item["id"] for item in self.manifest["items"] if item["status"] == "Implemented with evidence"]
        self.assertEqual(implemented, ["T02", "T03", "T05"])
        self.assertFalse(self.manifest["live_trading_authorized"])

    def test_implemented_without_ci_run_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][1]["evidence"] = ["docs/ROADMAP.md"]
        errors = validate(manifest, self.facts)
        self.assertTrue(any("CI run URL" in error for error in errors))

    def test_malformed_ci_run_urls_are_rejected(self):
        for bad_url in (
            "https://github.com/Osiris6900/osiris-eye/actions/runs/not-a-run",
            "https://github.com/Osiris6900/osiris-eye/actions/runs/123/extra",
            "https://github.com/Osiris6900/osiris-eye/actions/runs/0",
            "https://github.com/other/repo/actions/runs/123",
        ):
            with self.subTest(url=bad_url):
                manifest = copy.deepcopy(self.manifest)
                manifest["items"][1]["evidence"] = [bad_url]
                errors = validate(manifest, self.facts)
                self.assertTrue(any("CI run URL" in error for error in errors))

    def test_partial_without_blocker_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["blocker"] = " "
        self.assertTrue(any("T01" in error for error in validate(manifest, self.facts)))

    def test_false_acceptance_flag_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["status"] = "Implemented with evidence"
        errors = validate(manifest, self.facts)
        self.assertTrue(any("acceptance_satisfied" in error for error in errors))

    def test_stale_mutable_action_count_is_rejected(self):
        facts = copy.deepcopy(self.facts)
        facts["mutable_action_uses"] = 59
        self.assertTrue(any("mutable_action_uses" in error for error in validate(self.manifest, facts)))

    def test_checked_in_evidence_paths_exist(self):
        self.assertEqual(validate_evidence_paths(self.manifest, ROOT), [])

    def test_missing_evidence_path_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["evidence"].append("docs/evidence/does-not-exist.md")
        errors = validate_evidence_paths(manifest, ROOT)
        self.assertTrue(any("T01" in error and "does-not-exist" in error for error in errors))

    def test_evidence_path_escaping_repository_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["evidence"].append("../outside/evidence.md")
        errors = validate_evidence_paths(manifest, ROOT)
        self.assertTrue(any("stay in the repository" in error for error in errors))

    def test_artifact_names_and_urls_are_not_treated_as_paths(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["evidence"] = [
            "capacity-report-1-1 (downloaded ZIP SHA-256: " + "0" * 64 + ")",
            "https://github.com/Osiris6900/osiris-eye/actions/runs/1",
        ]
        self.assertEqual(validate_evidence_paths(manifest, ROOT), [])

    def test_blocking_steps_name_a_template(self):
        # Extracted from closed-unmerged Cursor PR #288, adapted: T03 has
        # since been implemented with evidence, so only the still-blocking
        # gates must name a template and stay unimplemented.
        for item_id in ("T04", "T06", "T09", "T14", "T20"):
            item = next(row for row in self.manifest["items"] if row["id"] == item_id)
            self.assertTrue(str(item.get("expected_artifact", "")).endswith(".schema.json"))
            self.assertNotEqual(item["status"], "Implemented with evidence")

    def test_missing_template_file_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        item = next(row for row in manifest["items"] if row["id"] == "T04")
        item["expected_artifact"] = "docs/evidence/missing.schema.json"
        self.assertTrue(any("expected_artifact missing" in error for error in validate(manifest, self.facts)))

    def test_dropped_template_field_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        item = next(row for row in manifest["items"] if row["id"] == "T06")
        del item["expected_artifact"]
        self.assertTrue(any("expected_artifact template required" in error for error in validate(manifest, self.facts)))

    def test_unexpected_template_field_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["expected_artifact"] = "docs/evidence/independent-review.schema.json"
        self.assertTrue(any("unexpected expected_artifact" in error for error in validate(manifest, self.facts)))

    def test_document_must_repeat_status(self):
        self.assertTrue(any("T02" in error for error in validate_document(self.manifest, "T02 missing")))

    def test_document_counts_must_match_json(self):
        document = DOC_PATH.read_text(encoding="utf-8")
        drifted = document.replace(
            "3 Implemented with evidence / 14 Partial / 3 Remaining",
            "4 Implemented with evidence / 13 Partial / 3 Remaining",
        )
        self.assertNotEqual(drifted, document)
        errors = validate_document(self.manifest, drifted)
        self.assertTrue(any("do not match" in error for error in errors))

    def test_document_without_count_claims_is_rejected(self):
        errors = validate_document(self.manifest, "no counts stated here")
        self.assertTrue(any("no Implemented/Partial/Remaining counts" in e for e in errors))

    def test_stale_current_pin_inventory_claim_is_rejected(self):
        document = DOC_PATH.read_text(encoding="utf-8")
        facts = self.manifest["facts"]
        current = (f"current inventory is {facts['workflow_files']} workflow "
                   f"files, {facts['pinned_action_uses']} pinned / "
                   f"{facts['mutable_action_uses']} mutable")
        self.assertIn(current, document)
        drifted = document.replace(
            current,
            "current inventory is 19 workflow files, 119 pinned / 0 mutable",
        )
        errors = validate_document(self.manifest, drifted)
        self.assertTrue(any("current inventory 19 workflow files" in e
                            for e in errors))

    def test_implemented_with_one_bad_evidence_commit_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][1]["evidence_commits"].append("not-a-sha")
        errors = validate(manifest, self.facts)
        self.assertTrue(any("every entry a full SHA" in error for error in errors))

    def test_implemented_without_evidence_entries_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][1]["evidence"] = []
        errors = validate(manifest, self.facts)
        self.assertTrue(any("bound evidence" in error or "CI run URL" in error for error in errors))

    def test_checked_in_commit_bindings_verify(self):
        errors = validate_commit_bindings(self.manifest, self.facts, ROOT)
        if is_shallow_repository(ROOT):
            # Depth-1 checkout (main CI python job): bindings cannot be
            # verified and must fail closed with the explicit reason. The
            # fetch-depth: 0 inventory workflow runs this same test with
            # full history and asserts the empty-error branch below.
            self.assertEqual(len(errors), 1)
            self.assertIn("shallow checkout", errors[0])
        else:
            self.assertEqual(errors, [])

    def test_shallow_checkout_fails_closed_with_explicit_reason(self):
        original = check_release_gate_status.is_shallow_repository
        check_release_gate_status.is_shallow_repository = lambda root=ROOT: True
        try:
            errors = validate_commit_bindings(self.manifest, self.facts, ROOT)
        finally:
            check_release_gate_status.is_shallow_repository = original
        self.assertEqual(len(errors), 1)
        self.assertIn("shallow checkout", errors[0])
        self.assertIn("fetch-depth: 0", errors[0])

    def test_missing_evidence_commit_fails_closed(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["evidence_commits"] = ["0" * 40]
        errors = validate_commit_bindings(manifest, self.facts, ROOT)
        if is_shallow_repository(ROOT):
            self.assertTrue(any("shallow checkout" in e for e in errors))
        else:
            self.assertTrue(any("T01" in e and "does not exist" in e for e in errors))

    def test_unreachable_advisory_source_commit_fails_closed(self):
        facts = copy.deepcopy(self.facts)
        facts["advisory_source_commit"] = "0" * 40
        errors = validate_commit_bindings(self.manifest, facts, ROOT)
        if is_shallow_repository(ROOT):
            self.assertTrue(any("shallow checkout" in e for e in errors))
        else:
            self.assertTrue(any("advisory_source_commit" in e for e in errors))

    def test_all_cargo_lockfiles_are_discovered_and_scanned(self):
        locks = [str(path.relative_to(ROOT)) for path in discover_cargo_locks(ROOT)]
        self.assertIn("services/p2p-node/fuzz/Cargo.lock", locks)
        self.assertEqual(self.facts["cargo_lockfiles"], locks)
        advisory = json.loads((ROOT / "docs" / "P2P_DEPENDENCY_ADVISORIES.json").read_text(encoding="utf-8"))
        for lock in locks:
            self.assertIn(lock, advisory["source"]["inputs"])
        # hickory 0.26.4 exists only in the fuzz lock; it must be visible.
        self.assertIn("0.26.4", self.facts["cargo_versions"]["hickory-proto"])

    def test_yaml_workflows_are_counted(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            workflows = Path(tmp) / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "a.yml").write_text("steps:\n  - uses: actions/checkout@" + "a" * 40 + "\n")
            (workflows / "b.yaml").write_text("steps:\n  - uses: actions/setup-python@v5\n")
            files, pinned, mutable = action_counts(Path(tmp))
            self.assertEqual((files, pinned, mutable), (2, 1, 1))



    def _flip(self, gate_id):
        manifest = copy.deepcopy(self.manifest)
        item = next(i for i in manifest["items"] if i["id"] == gate_id)
        item.update(status="Implemented with evidence", acceptance_satisfied=True,
                    evidence=["https://github.com/Osiris6900/osiris-eye/actions/runs/123"],
                    evidence_commits=["a" * 40])
        item.pop("blocker", None)
        return manifest, item

    def test_external_gate_cannot_be_flipped_without_signoff(self):
        for gate in ("T06", "T09", "T18", "T20"):
            manifest, _ = self._flip(gate)
            self.assertTrue(any("independent_signoff" in e for e in validate(manifest, self.facts)), gate)

    def test_external_gate_signoff_must_bind_candidate_and_artifact(self):
        manifest, item = self._flip("T20")
        item["independent_signoff"] = {
            "reviewer": "Jane Reviewer", "organization": "Independent Assurance Ltd",
            "candidate_commit": "c" * 40, "artifact_sha256": "not-a-digest",
            "decision": "approved_live", "date": "2999-01-01"}
        errors = validate(manifest, self.facts)
        for needle in ("candidate_commit", "artifact_sha256", "approved_paper_only", "date"):
            self.assertTrue(any(needle in e for e in errors), needle)

    def _signoff(self, item, reviewer="Jane Reviewer",
                 organization="Independent Assurance Ltd", digest=None):
        item["independent_signoff"] = {
            "reviewer": reviewer, "organization": organization,
            "candidate_commit": "a" * 40,
            "artifact_sha256": digest or hashlib.sha256(
                b"independent signoff artifact fixture").hexdigest(),
            "decision": "approved_paper_only", "date": "2026-01-01"}

    def test_placeholder_signoff_rejected_and_real_shape_accepted(self):
        manifest, item = self._flip("T06")
        self._signoff(item, reviewer="PENDING", organization="operator")
        self.assertTrue(any("placeholder" in e for e in validate(manifest, self.facts)))
        self._signoff(item)
        self.assertEqual(validate(manifest, self.facts), [])

    def test_repeated_hex_filler_artifact_digest_rejected(self):
        # "b" * 64 used to be accepted as a real signoff artifact digest:
        # the digest has no other offline verification, so repeated-block
        # filler must not bind an external gate promotion.
        manifest, item = self._flip("T06")
        for digest in ("b" * 64, "0" * 64, "ab" * 32, "deadbeef" * 8,
                       "0123456789abcdef" * 4, ("abc" * 22)[:64]):
            with self.subTest(digest=digest[:12]):
                self._signoff(item, digest=digest)
                self.assertTrue(any("artifact_sha256" in e
                                    for e in validate(manifest, self.facts)))
        self._signoff(item)
        self.assertEqual(validate(manifest, self.facts), [])

    def test_owner_and_self_signoff_names_rejected(self):
        manifest, item = self._flip("T06")
        for reviewer, organization in (
                ("owner", "Independent Assurance Ltd"),
                ("Hayat", "Independent Assurance Ltd"),
                ("self-review", "internal team"),
                ("Jane Reviewer", "Osiris6900"),
                ("Operator Hayat", "Osiris Eye internal"),
                ("author", "in-house"),
                ("pending review", "TBD team"),
                ("project maintainer", "first-party reviewer")):
            with self.subTest(reviewer=reviewer, organization=organization):
                self._signoff(item, reviewer=reviewer,
                              organization=organization)
                self.assertTrue(any("self-signoff" in e
                                    for e in validate(manifest, self.facts)))
        # Token matching: a surname or legal name merely containing a
        # first-party word is still representable as a real reviewer.
        self._signoff(item, reviewer="Jane Selfridge",
                      organization="Internal Audit Partners LLP")
        self.assertEqual(validate(manifest, self.facts), [])

    def test_malformed_or_duplicate_evidence_commits_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][1]["evidence_commits"] = ["a" * 40, "not-a-sha", "a" * 40]
        self.assertTrue(any("evidence_commit" in e for e in validate(manifest, self.facts)))

    def test_bool_open_pr_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["open_prs"] = [True]
        self.assertTrue(any("open_prs" in e for e in validate(manifest, self.facts)))

    def test_stale_advisory_cannot_be_laundered_by_declaring_it(self):
        # Declared == actual == False used to pass: agreement with a
        # stale scan is still a stale scan (#348/T01).
        manifest = copy.deepcopy(self.manifest)
        facts = copy.deepcopy(self.facts)
        manifest["facts"]["advisory_inputs_match_worktree"] = False
        facts["advisory_inputs_match_worktree"] = False
        errors = validate(manifest, facts)
        self.assertTrue(any("advisory report does not cover/match" in e
                            for e in errors))

    def test_unresolved_python_sbom_cannot_be_laundered_by_declaring_it(self):
        manifest = copy.deepcopy(self.manifest)
        facts = copy.deepcopy(self.facts)
        manifest["facts"]["sbom_marks_python_unresolved"] = True
        facts["sbom_marks_python_unresolved"] = True
        errors = validate(manifest, facts)
        self.assertTrue(any("SBOM marks Python" in e for e in errors))

    def test_advisory_must_cover_non_cargo_inputs(self):
        import hashlib
        advisory = json.loads(
            (ROOT / "docs" / "P2P_DEPENDENCY_ADVISORIES.json")
            .read_text(encoding="utf-8"))
        inputs = copy.deepcopy(advisory["source"]["inputs"])
        locks = {str(p.relative_to(ROOT)) for p in discover_cargo_locks(ROOT)}
        self.assertTrue(advisory_inputs_match(ROOT, inputs, locks))
        for dropped in ("apps/web/package-lock.json",
                        "services/quant-api/requirements-lock.txt",
                        "services/quant-api/pyproject.toml",
                        sorted(locks)[0]):
            with self.subTest(dropped=dropped):
                reduced = {k: v for k, v in inputs.items() if k != dropped}
                self.assertFalse(advisory_inputs_match(ROOT, reduced, locks))
        # A digest that no longer matches the worktree fails closed.
        tampered = copy.deepcopy(inputs)
        tampered["apps/web/package-lock.json"]["sha256"] = "0" * 64
        self.assertFalse(advisory_inputs_match(ROOT, tampered, locks))
        # Missing files and escaping paths fail closed, never raise.
        ghost = copy.deepcopy(inputs)
        ghost["docs/does-not-exist.lock"] = {
            "sha256": hashlib.sha256(b"").hexdigest()}
        self.assertFalse(advisory_inputs_match(ROOT, ghost, locks))
        escaping = copy.deepcopy(inputs)
        escaping["../outside.lock"] = {"sha256": "0" * 64}
        self.assertFalse(advisory_inputs_match(ROOT, escaping, locks))
        self.assertFalse(advisory_inputs_match(ROOT, None, locks))

if __name__ == "__main__":
    unittest.main()
