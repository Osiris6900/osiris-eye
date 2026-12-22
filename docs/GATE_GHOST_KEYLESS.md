# Gate ghost keyless evidence prep

`scripts/gate_ghost_keyless_evidence.py` wires the local keyless (ghost)
data pipeline into gate/data-pipeline **evidence preparation** for
T07/T08/T10: it reads the hash-chained keyless archive
(`keyless_pipeline.archive_summary`: chain verification + freshness) and,
optionally, an offline ghost consistency fixture
(`scripts/check_ghost_keyless_consistency.py`), and emits one JSON prep
artifact.

```sh
python3 scripts/gate_ghost_keyless_evidence.py \
  [--archive PATH] [--ghost-fixture fixture.json] [--output prep.json]
```

Exit code is `0` only when the archive is fresh, the chain verifies and
the ghost fixture (if given) is consistent; otherwise `2`.

## Honesty labels (non-negotiable)

- Keyless is **not licensed**. Every artifact carries `licensed=false`,
  `vendor_rights_verified=false`, `redistribution_authorized=false`,
  `relay_to_peers_authorized=false`, `live_trading_authorized=false`.
- **T09 stays `Remaining`** with `acceptance_satisfied=false`. Fresh,
  consistent ghost data never satisfies feed-entitlement/redistribution
  acceptance; that still requires original source-owner licences and
  independent rights approval.
- This is `evidence_prep_only`: it never writes
  `docs/release-gate-status.json`, never promotes a gate (counts stay
  3 Implemented / 14 Partial / 3 Remaining), and never closes an issue.

## Fail-closed behaviour

- Missing archive → `keyless_archive_unavailable`, `not_ready`.
- Stale/missing series → `keyless_archive_stale`, signals withheld.
- Broken/tampered hash chain → `keyless_archive_rejected:<reason>`.
- Divergent/stale ghost observations → `ghost_consistency_rejected:<...>`.
- Any input claiming `licensed=true` (or redistribution/relay/live
  rights, or `acceptance_satisfied=true`) →
  `licence_or_rights_claim_rejected:<paths>`; the claim is never
  laundered into evidence.

Tests: `scripts/test_gate_ghost_keyless_evidence.py` (offline, synthetic
temp-dir archives), exercised by the `verify_all.py` engineering profile
(`gate-ghost-keyless` check). Direct workflow wiring is pending the
owner `.github/workflows` push (the automation GitHub App has no
workflows permission), tracked in `scripts/check_ci_test_coverage.py`
`PENDING_WORKFLOW_WIRING`.
