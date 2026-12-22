#!/usr/bin/env python3
"""Tests for the draft-release workflow guard."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_release_pipeline import doc_problems, workflow_problems  # noqa: E402

SHA = "a" * 40
GOOD = f"""name: Release pipeline (draft only)
on:
  workflow_dispatch:
    inputs:
      version:
        required: true
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@{SHA} # v4
      - run: echo live_trading_authorized=false
  attest:
    needs: build
    runs-on: ubuntu-latest
    permissions:
      contents: read
      id-token: write
      attestations: write
    steps:
      - uses: actions/attest-build-provenance@{SHA} # v2.4.0
  release:
    needs: attest
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - run: gh release create "$VERSION" --draft --notes-file notes.md
"""


class WorkflowGuardTests(unittest.TestCase):
    def test_good_workflow_passes(self):
        self.assertEqual(workflow_problems(GOOD), [])

    def test_auto_trigger_rejected(self):
        bad = GOOD.replace("  workflow_dispatch:", "  push:\n    tags: ['v*']\n  workflow_dispatch:")
        self.assertTrue(any("auto-trigger" in p for p in workflow_problems(bad)))

    def test_unpinned_action_rejected(self):
        bad = GOOD.replace(f"actions/checkout@{SHA}", "actions/checkout@v4")
        self.assertTrue(any("unpinned" in p for p in workflow_problems(bad)))

    def test_write_permissions_confined(self):
        bad = GOOD.replace("  build:\n    runs-on: ubuntu-latest",
                           "  build:\n    runs-on: ubuntu-latest\n    permissions:\n      contents: write\n      id-token: write")
        problems = workflow_problems(bad)
        self.assertTrue(any("contents: write outside" in p for p in problems))
        self.assertTrue(any("id-token: write outside" in p for p in problems))

    def test_publish_and_tag_push_rejected(self):
        bad = GOOD.replace("--draft", "--draft=false") + "\n      - run: git push origin v1\n"
        problems = workflow_problems(bad)
        self.assertTrue(any("git tags" in p for p in problems))
        self.assertTrue(any("publish" in p for p in problems))


class DocStaleFactTests(unittest.TestCase):
    GOOD_DOC = "Landed in-tree. SBOM from 5\u00d7 `Cargo.lock` files. draft"

    def test_current_facts_pass(self):
        self.assertEqual(doc_problems(self.GOOD_DOC, True, 5), [])

    def test_patch_claim_rejected_once_landed(self):
        bad = self.GOOD_DOC + " Ships as a patch until a human lands it."
        self.assertTrue(any("stale claim" in p
                            for p in doc_problems(bad, True, 5)))

    def test_wrong_cargo_lock_count_rejected(self):
        bad = self.GOOD_DOC.replace("5\u00d7", "4\u00d7")
        self.assertTrue(any("Cargo.lock" in p
                            for p in doc_problems(bad, True, 5)))

    def test_missing_landed_statement_rejected(self):
        bad = "SBOM from 5\u00d7 `Cargo.lock` files."
        self.assertTrue(any("Landed in-tree" in p
                            for p in doc_problems(bad, True, 5)))


if __name__ == "__main__":
    unittest.main()
