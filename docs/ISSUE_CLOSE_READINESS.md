# Issue-close readiness automation

Code for the 32 open issues has largely merged (speed rounds from #716
through #887 on `main` @ `d501b11`, 2026-12-24; 0 PRs open at that
point),
but **0/32 open issues are close-ready** (the checker registry in
`scripts/issue_close_readiness.py` still lists 33 issues including
#380, which has since closed on GitHub, so the checker's printed
denominator remains 33 until that registry is pruned in code):
every issue still has acceptance items that only external evidence
can satisfy — a genuine independent second host, an
independent reviewer, a vendor licence, an owner signoff, or a real
deployment. The owner decisions of 2026-12-23
([OWNER_DECISIONS_2026_12_23.md](OWNER_DECISIONS_2026_12_23.md) — keyless
ghost data own-node only, no reviewer commissioned for the owner's use,
haan for paper limits/deployment) change none of that: they close no
issue and satisfy no acceptance item. This automation makes closing
honest and mechanical the day that evidence arrives. It never closes an
issue and never posts anything.

PAPER-ONLY throughout: `live_trading_authorized=false`. Evidence claiming
live trading is authorized is rejected, never honoured.

## Run the checker

```bash
python scripts/issue_close_readiness.py            # human-readable report
python scripts/issue_close_readiness.py --json     # machine-readable report
python scripts/issue_close_readiness.py --issue 366
python scripts/issue_close_readiness.py --prepare-close-comments /tmp/drafts
```

With no evidence present the output ends with
`close-ready: 0/33 (live_trading_authorized=false)` and lists, per issue,
each missing item with its evidence type and rejection reasons.

Exit codes: `0` scan completed; `1` `--require-ready` given and nothing is
close-ready, or `--strict` given and invalid/unrecognized evidence exists;
`2` usage/I/O error (unknown `--issue`, or an explicitly named
`--evidence-dir` that does not exist).

## When external evidence arrives

1. Drop one JSON file per issue into `docs/external-evidence/`, named
   `<issue>.json` (e.g. `docs/external-evidence/366.json`). Supporting
   artifacts (signed PDFs, run logs) can live beside it, e.g. under
   `docs/external-evidence/artifacts/`, and are referenced by URI + SHA-256.
2. Re-run the checker. It auto-detects the file, validates every remaining
   item for that issue fail-closed, and reports `CLOSE-READY` only when
   **all** items pass. Partial or invalid evidence lists exactly which
   items are still missing and why.
3. Run with `--prepare-close-comments <dir>` to write a draft close
   comment (`<issue>-close-comment.md`) for close-ready issues only.
4. A human reviews the draft, posts it, and closes the issue manually.
   The checker never posts and never closes.

## Evidence file schema

```json
{
  "schema": "osiris.issue-close-evidence.v1",
  "issue": 366,
  "live_trading_authorized": false,
  "items": {
    "independent-host-p2p-evidence": {
      "evidence_type": "independent_host",
      "signed": true,
      "signed_on": "2026-12-20",
      "signer": {"name": "…", "org": "…", "role": "operator"},
      "statement": "What was run, where, and what passed (≥20 chars).",
      "artifact": {"uri": "docs/external-evidence/artifacts/366-run.log",
                   "sha256": "<64 lowercase hex chars>"},
      "independent_hosts_verified": true,
      "same_host": false,
      "overlay_only": false,
      "machine_id_sha256": ["<sha256 of machine A id>",
                            "<sha256 of machine B id>"]
    }
  }
}
```

Item ids and evidence types per issue are defined in `REGISTRY` in
`scripts/issue_close_readiness.py` (run the checker to see what each issue
still needs). Every item needs `evidence_type`, `signed: true`,
`signed_on` (ISO date, not in the future), a real `signer.name`, a
non-placeholder `statement`, and an `artifact` with URI + SHA-256.
Type-specific requirements:

| Evidence type | Extra required fields |
|---|---|
| `independent_host` | `independent_hosts_verified: true`, `same_host: false`, `overlay_only: false`, ≥2 distinct `machine_id_sha256` hashes |
| `independent_reviewer` | `signer.org`, `independence_attested: true`, signer role not owner/author/self |
| `vendor_licence` | `licensed: true`, `vendor`, `licence_reference`, non-empty `permitted_uses`, unexpired `expires_on` |
| `owner_signoff` | `signer.role: "owner"` |
| `deployment` | `environment`, `deployed_commit` (40-hex commit SHA) |

## Fail-closed rules (what gets rejected, and why)

- Placeholder text anywhere it matters (`TODO`, `TBD`, `example`, `sample`,
  `draft`, `unsigned`, `<…>`, …), missing/short statements, placeholder
  artifact URIs or all-same-character hashes.
- Unsigned items, future-dated signatures, expired licences.
- Same-host runs and overlay-only reachability (e.g. Tailscale-only) as
  "independent host" evidence; fewer than two distinct machine hashes.
- Keyless/unlicensed feeds as vendor evidence (`licensed` must be `true`).
- Self-review: a reviewer who is the owner or an author, or who does not
  attest independence.
- Any `live_trading_authorized: true` claim, at file or item level.
- Malformed JSON, wrong schema/issue number, unknown item ids — the issue
  stays not-ready and the reason is named. Unrecognized files in the
  evidence directory are reported and ignored (never silently counted).

## Registry maintenance

When an issue genuinely closes, remove it from `REGISTRY` (and from the
expected set in `scripts/test_issue_close_readiness.py`) in the same PR
that records the evidence, so the denominator stays honest. When a new
issue opens with external acceptance, add it with its exact remaining
items. The test suite is registered in `PENDING_WORKFLOW_WIRING` in
`scripts/check_ci_test_coverage.py` and exercised by the `verify_all.py`
engineering profile (`issue-close-readiness` check) until an owner can
push the direct `ci.yml` step (see `docs/CI_WORKFLOW_WIRING_PENDING.md`).
