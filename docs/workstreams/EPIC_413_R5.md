# #413 institutional hardening — round-5 re-audit

Base: `main` 33f07a2. Branch: `r5/issue-413` (local only).
Invariants: paper-only, `live_trading_authorized=false`, no fabricated
evidence/reviews/entitlements/signoffs, no billing/marketplace/live
anything, no test weakening. PRs #572–#576 (p2p/quant/kernel/web/CI hunts)
were not duplicated; this slice touches only a new pure module, its tests,
and this doc. New primitives are deliberately not router-wired (same
precedent as round 2): exposing them is a separate review decision.

Re-audit vs `EPIC_DECOMPOSITION_R2.md`: the two round-2 #413 slices
(`backtest_integrity.py`, `health.py`) and the round-3 gated routes are on
main. The remaining code-fixable gaps were deterministic, fail-closed
checks for the other eight packages plus walk-forward evidence and
feed-freshness for the first/tenth. All are implemented in
`services/quant-api/src/osiris_api/research_lab/institutional.py` with
`tests/test_epic_institutional_413.py` (9 tests). A primitive is not
production certification and ticks no epic checkbox by itself.

| # | Package | Implemented now (this branch) | Precise external remainder |
|---|---|---|---|
| 1 | Historical backtesting | `walk_forward_evidence`: train<test ordering, non-overlapping OOS windows, costs required, min folds | Licensed point-in-time historical dataset (vendor licence, owner) for real-data evidence |
| 2 | Model training pipeline | `model_promotion_gate`: lineage hash, PSI bound, leakage check, distinct rollback; never promotes, human approval always required | Independent model-validation signoff (named human reviewer) |
| 3 | Smart order routing | `sor_select_venue`: sandbox/paper only, live+stale+insufficient excluded, all-in cost ranking, deterministic idempotency key, `routed=False` always | Authenticated sandbox venue credentials (owner-supplied); live routing stays unauthorized |
| 4 | Portfolio optimization | `constrained_allocation`: cap projection (sum=1, each≤cap), infeasible cap and stress>drawdown-budget fail closed with no allocation | Independent risk approval of limits (human) |
| 5 | Market microstructure | `book_snapshot_metrics`: crossed/unsorted/empty rejected; mid, spread bps, microprice, imbalance, depth | Licensed order-book data for empirical calibration (vendor licence) |
| 6 | News/event intelligence | `event_intelligence_audit`: rights must be licensed/public, provenance required, published-after-signal rejected, dedup by source+id and content hash | Licensed news source rights (vendor licence, owner) |
| 7 | Distributed storage | `journal_reconcile`: hash-chain link + consecutive-seq verification, common prefix, missing seqs, split-brain detection | Cross-peer consistency evidence on a second independent host (#366) |
| 8 | Disaster recovery / HA | `dr_drill_assessment`: RTO/RPO measured from supplied timestamps; missing/out-of-order ⇒ `unknown`, never a pass | Independent-host backup/restore drill actually run, with measured RTO/RPO (#322) |
| 9 | Security / independent audit | `key_rotation_status`: overdue/undated active keys are violations; reports only, rotates nothing | External cryptography review + signed acceptance (#323); owner performs real rotation |
| 10 | Production observability | `feed_freshness_alerts`: stale/unknown-age/duplicate feeds alert; unknown never fresh (extends round-2 `health.py`) | Production deployment + alerting destination (owner decisions; no prod rollout authorized) |

## Close-ready: NO

Proof: every package above still has an external remainder that code
cannot satisfy — vendor licences/entitlements (1, 5, 6), independent human
signoffs (2, 4, 9), owner-supplied sandbox credentials (3), second
independent host evidence (7, 8), and owner deployment decisions (10).
No checkbox is ticked by this branch; it removes the remaining
code-fixable primitive gaps only.
