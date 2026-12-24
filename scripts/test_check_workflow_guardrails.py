"""Good/bad fixture tests for check_workflow_guardrails (fail-closed)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import check_workflow_guardrails as g

SHA = "a" * 40
GOOD = f"""name: ci
on: [pull_request, push]
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@{SHA} # v4
      - run: echo ok
"""


def run(files: dict[str, str], allowlist=None) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".github" / "workflows").mkdir(parents=True)
        for rel, text in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        with mock.patch.object(g, "WRITE_ALLOWLIST", allowlist or {}):
            return g.check(root)


def wf(body: str) -> dict[str, str]:
    return {".github/workflows/ci.yml": body}


class GuardrailsTests(unittest.TestCase):
    def test_good_workflow_passes(self):
        self.assertEqual(run(wf(GOOD)), [])

    def test_empty_scan_fails(self):
        self.assertTrue(run({}))

    def test_missing_top_level_permissions_fails(self):
        self.assertTrue(run(wf(GOOD.replace("permissions:\n  contents: read\n", ""))))

    def test_write_all_and_read_all_fail(self):
        for bad in ("write-all", "read-all"):
            body = GOOD.replace("permissions:\n  contents: read", f"permissions: {bad}")
            self.assertTrue(run(wf(body)), bad)

    def test_unknown_scope_and_bad_level_fail(self):
        self.assertTrue(run(wf(GOOD.replace("contents: read", "contents: admin"))))
        self.assertTrue(run(wf(GOOD.replace("contents: read", "bogus-scope: read"))))

    def test_top_level_write_fails(self):
        self.assertTrue(run(wf(GOOD.replace("contents: read", "contents: write"))))

    def test_pr_write_job_fails_even_if_allowlisted(self):
        body = GOOD.replace(
            "    runs-on: ubuntu-latest",
            "    permissions:\n      contents: write\n    runs-on: ubuntu-latest",
        )
        allow = {("ci.yml", "test"): {"contents": "x" * 30}}
        errors = run(wf(body), allow)
        self.assertTrue(any("PR-triggered" in e for e in errors), errors)

    def test_dispatch_write_job_needs_allowlist(self):
        body = GOOD.replace("on: [pull_request, push]", "on: [workflow_dispatch]")
        body = body.replace(
            "    runs-on: ubuntu-latest",
            "    permissions:\n      contents: write\n    runs-on: ubuntu-latest",
        )
        self.assertTrue(run(wf(body)))  # not allowlisted
        allow = {("ci.yml", "test"): {"contents": "justified write for fixture"}}
        self.assertEqual(run(wf(body), allow), [])

    def test_stale_allowlist_entry_fails(self):
        allow = {("ci.yml", "test"): {"contents": "justified but unused entry"}}
        errors = run(wf(GOOD), allow)
        self.assertTrue(any("stale" in e for e in errors), errors)

    def test_pr_secrets_reference_fails_but_filename_does_not(self):
        bad = GOOD.replace("echo ok", "echo ${{ secrets.TOKEN }}")
        self.assertTrue(run(wf(bad)))
        ok = GOOD.replace("echo ok", "python scripts/scan_committed_secrets.py")
        self.assertEqual(run(wf(ok)), [])

    def test_secrets_inherit_fails(self):
        body = GOOD.replace(
            "  test:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - uses: actions/checkout@{SHA} # v4\n      - run: echo ok",
            "  test:\n    uses: ./.github/workflows/reuse.yml\n    secrets: inherit",
        )
        self.assertTrue(run(wf(body)))

    def test_pull_request_target_head_checkout_fails(self):
        body = GOOD.replace("on: [pull_request, push]", "on: [pull_request_target]")
        body = body.replace(
            "echo ok", "echo ${{ github.event.pull_request.head.sha }}")
        self.assertTrue(run(wf(body)))

    def test_persist_credentials_in_pr_fails(self):
        body = GOOD.replace(
            f"- uses: actions/checkout@{SHA} # v4",
            f"- uses: actions/checkout@{SHA} # v4\n"
            "        with:\n          persist-credentials: true",
        )
        self.assertTrue(run(wf(body)))

    def test_unpinned_and_uncommented_actions_fail(self):
        self.assertTrue(run(wf(GOOD.replace(f"@{SHA} # v4", "@v4"))))
        self.assertTrue(run(wf(GOOD.replace(" # v4", ""))))

    def test_docker_and_container_digest_rules(self):
        bad = GOOD.replace(
            f"actions/checkout@{SHA} # v4", "docker://alpine:latest")
        self.assertTrue(run(wf(bad)))
        good = GOOD.replace(
            f"actions/checkout@{SHA} # v4",
            "docker://alpine@sha256:" + "b" * 64)
        self.assertEqual(run(wf(good)), [])
        bad_container = GOOD.replace(
            "    runs-on: ubuntu-latest",
            "    runs-on: ubuntu-latest\n    container: alpine:latest")
        self.assertTrue(run(wf(bad_container)))

    def test_local_composite_is_resolved_and_checked(self):
        files = wf(GOOD.replace(
            f"actions/checkout@{SHA} # v4", "./.github/actions/local"))
        files[".github/actions/local/action.yml"] = (
            "name: local\nruns:\n  using: composite\n  steps:\n"
            "    - uses: actions/setup-python@v5\n      shell: bash\n")
        self.assertTrue(run(files))  # inner mutable ref caught
        del files[".github/actions/local/action.yml"]
        self.assertTrue(run(files))  # missing composite fails closed

    def test_workflow_run_secrets_need_origin_guard(self):
        body = GOOD.replace("on: [pull_request, push]", "on: [workflow_run]")
        body = body.replace("echo ok", "echo ${{ secrets.TOKEN }}")
        self.assertTrue(run(wf(body)))
        guarded = body.replace(
            "    runs-on: ubuntu-latest",
            "    if: github.event.workflow_run.head_branch == 'main'\n"
            "    runs-on: ubuntu-latest")
        self.assertEqual(run(wf(guarded)), [])

    def test_unparseable_yaml_fails(self):
        self.assertTrue(run(wf("on: [unclosed\n")))


    def test_duplicate_yaml_keys_fail(self):
        body = GOOD.replace(
            "permissions:\n  contents: read",
            "permissions:\n  contents: write\npermissions:\n  contents: read")
        self.assertTrue(run(wf(body)))

    def test_bracket_secret_ref_in_pr_fails(self):
        body = GOOD.replace("echo ok", "echo ${{ secrets['MY_SECRET'] }}")
        self.assertTrue(run(wf(body)))

    def test_pull_request_target_head_ref_fails(self):
        body = GOOD.replace("on: [pull_request, push]", "on: [pull_request_target]")
        body = body.replace("echo ok", "echo ${{ github.head_ref }}")
        self.assertTrue(run(wf(body)))

    def test_malformed_job_shapes_fail_not_crash(self):
        bad_services = GOOD.replace(
            "    runs-on: ubuntu-latest",
            "    runs-on: ubuntu-latest\n    services: [db]")
        self.assertTrue(run(wf(bad_services)))
        bad_with = GOOD.replace(
            "- run: echo ok", "- run: echo ok\n        with: oops")
        self.assertTrue(run(wf(bad_with)))
        bad_steps = GOOD.replace(
            "    steps:\n      - uses: actions/checkout@" + SHA + " # v4\n      - run: echo ok",
            "    steps: oops")
        self.assertTrue(run(wf(bad_steps)))

if __name__ == "__main__":
    unittest.main()
