# Issue #409 — integration master: seven-track evidence gate (R5)

Paper-only throughout: `live_trading_authorized=false` is required in the
manifest and in every evidence artifact. Nothing here is independent
acceptance, a vendor entitlement, a review, or a signoff; the validators are
offline completeness preflights and explicitly report
`independent_acceptance_verified: false`.

## What was wrong on main 33f07a2

`scripts/check_master_integration.py` could return `passed: true` for a
manifest that had **no evidence at all** for #409 tracks 1 (browser E2E),
2 (dashboard), 3 (canonical paper account), the OOS/walk-forward part of
track 6, or the HA/RTO/RPO part of track 7; whose 12 non-security artifacts
were the *same copied free-text file* under different names; with
`live_trading_authorized: true`; and with a security review dated year 2999.
`scripts/check_integrated_paper_release.py` likewise accepted
`live_trading_authorized: true` and was not bound to any candidate commit.
`scripts/master_integration_preflight.py --skip-cargo` reported
`passed: true` although cargo/audit never ran, and counted missing proposed
modules as `ok: true`.

## Changes (fail-closed, breaking manifest shape)

- Master gate now requires 18 gates covering all seven tracks
  (`TRACK_GATES`): adds `browser_e2e`, `dashboard_backend`,
  `canonical_paper_account`, `model_oos_walkforward`, `ops_ha_rto_rpo`.
- Every non-security artifact must be structured JSON
  (`schema: osiris.master_gate_evidence.v1`) bound to its gate and the exact
  candidate `commit_sha`, recording `passed: true`, `independent: true`,
  `attestor`, `evidence_source`, `summary`, a fresh (≤366 days, not future)
  `generated_at`, and `live_trading_authorized: false`. Any live/broker flag
  present must be false and `external_order_count` must be 0.
- Artifact reuse is rejected by normalized path, identical digest/content,
  and hardlink inode. Duplicate JSON keys, unknown manifest/gate keys,
  placeholder all-same-character commits, symlinks, traversal, empty and
  >10 MiB artifacts all fail.
- Security review: future/stale `review_date`, duplicate finding ids, and
  missing `live_trading_authorized: false` now fail (existing approved /
  independent / unresolved-critical-high checks retained).
- Integrated paper release: exact key set, exact candidate `commit_sha`,
  and `live_trading_authorized: false` required; CLI rejects duplicate keys
  and unreadable evidence with a JSON error instead of a traceback.
- Preflight: `--skip-cargo` reports `passed: false`, `complete: false`,
  `cargo_skipped: true`; missing proposed modules report `ok: false`
  (informational, excluded from the required-check result).

Old manifests will fail until regenerated in the new shape — that is the
intended fail-closed behavior; no checkbox is ticked by this change.

## Per-track status (unchanged by this slice; evidence still external)

1. Browser E2E — gate exists now; sanitized exact-commit evidence + independent review still required.
2. Dashboard — gate exists now; backend-backed data + authz E2E evidence still required.
3. Canonical paper account — gate exists now; ledger reconciliation evidence + independent acceptance still required.
4. P2P — sustained independent-host NAT/relay/outage evidence still required (second host).
5. Market data — vendor entitlement/rights + provenance evidence still required (owner/vendor).
6. Models/execution — deterministic OOS/walk-forward evidence + independent risk approval still required.
7. Operations/security — independent-host backup/restore, measured RTO/RPO, HA/split-brain, external crypto review/signoff still required.

Close-ready: **NO**. This slice only makes the acceptance gate incapable of
passing without per-track, structured, commit-bound evidence; it supplies
none of that evidence.
