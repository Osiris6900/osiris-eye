# Workflow guardrails

`scripts/check_workflow_guardrails.py` is the fail-closed static checker for
GitHub Actions permission/token shape. It complements, and does not replace,
`scripts/check_action_pins.py`, `scripts/check_action_pinning.py` (mutable
action references) and `scripts/check_ci_test_coverage.py` (CI coverage
ratchet).

Rules enforced:

- Explicit top-level `permissions` mapping in every workflow;
  `write-all`/`read-all` rejected anywhere; unknown scopes/levels rejected.
- Write scopes are job-scoped only and must appear in `WRITE_ALLOWLIST`
  (in the checker) with a justification. Stale allowlist entries fail.
- `pull_request`/`pull_request_target` workflows never get write scopes,
  `secrets.*` references, `secrets: inherit`, or
  `persist-credentials: true`; `pull_request_target` must not check out the
  PR head.
- `secrets: inherit` rejected everywhere; `workflow_run` jobs using
  secrets/write must guard on the originating run's head repo/branch.
- Actions pinned to a full commit SHA with a version comment; local
  composite actions resolved and checked recursively; `container:`/
  `services:`/`docker://` images digest-pinned.

Run: `python scripts/check_workflow_guardrails.py`
Tests: `python -m unittest discover -s scripts -p 'test_check_workflow_guardrails.py' -v`

Known finding at introduction (base `33f07a2`):
`ghost-sniffer-lock-refresh.yml` granted top-level `contents: write` on a
`pull_request` trigger with `persist-credentials: true`. The accompanying
workflow patch converts it to owner-initiated `workflow_dispatch` with
job-scoped write and wires this checker into `ci.yml`. Until that patch is
applied by someone with workflows permission, the checker correctly fails
on that workflow. Static shape only; pinned commits are not audited here.
