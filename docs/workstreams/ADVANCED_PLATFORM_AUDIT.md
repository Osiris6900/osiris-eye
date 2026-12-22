# Advanced platform audit — #386–#400 (2026-12-21)

Base audited: `dd818e43b9051ace09234f6a697c6887d14d0837`. **Merged-state update (2026-12-21):** the slices below are now on `main` via PR #559 (merge commit `29b31896e5c89eb2f76049f58e8bdef6934f7f9e`, superseding #557), together with the import/journal/socket fixes in PR #555 (`079a3fc33065a9b7bbae4e4f827aacfdc51aa73a`). Merging and green CI are engineering evidence only — they do not satisfy the production-deployment / independent-acceptance remainder in the table, tick any gate, or close any issue. Paper-only throughout:
`live_trading_authorized=false`, no live orders, ghost/keyless, licensed
sources only, fail-closed risk. This audit does **not** tick any acceptance
gate and does not close any issue: per the latest issue comments (2026-12-19)
every issue below remains open until production deployment plus independent
evidence/acceptance. Local test passes are engineering evidence only.

## What already existed on base

Deep implementations (not stubs): control-plane experiment registry
(`control_plane/experiments.py`, #400), feature store (`features.py`, #392),
drift monitor with quarantine (`drift.py`, #393), shadow service
(`shadow.py`, #394), signal resolver (`signals.py`, #391), paper attribution
(`paper_attribution.py`, #395), paper stress (`paper_stress.py`, #388),
exchange calendar + holiday calendar (`exchange_calendar.py`,
`exchange_holiday_calendar.py`, #386) — each with substantial test suites.
Thin duplicates also exist in `research_lab/` and `prod_services/`; those
contained real defects (below) despite being wired into `osiris_api.main`.

## Defects found on base and fixed in merged PR #559 (originally branch `ws/advanced-platform`)

1. `research_lab` used `Dict` without importing it in 7 modules, making the
   package — and `osiris_api.main`, which includes its router — unimportable;
   `test_research_lab.py` could not even collect on base.
2. Liquidity cache hit returned a bare float; a miss reported `cached=True`.
   Shadow book used the first level instead of best bid/ask and crashed on an
   empty book. Signal service reported `routed=True`, contradicting
   paper-only. TCA/signals/liquidity accepted NaN/negative/zero-volume input.
3. Brinson attribution iterated portfolio segments only, so benchmark-only
   segments broke `allocation+selection+interaction == Rp − Rb`
   (0.025 vs 0.05 in the regression case). PSI required equal sample sizes
   (statistically wrong) and accepted NaN/empty. Stress had no risk-limit
   breach report despite #388's scope and accepted shocks below −100%.
4. Experiment registries silently overwrote metrics for an existing config
   hash, contradicting immutability. Reconcile audit hash covered only the
   diff, so different states with the same diff collided. Command centre and
   calendar helpers accepted empty/invalid input silently.

## Classification

Categories: A = code-fixable locally (done in slices above, acceptance still
open), B = docs/evidence reconciliation, C = blocked on external/human input,
D = master tracker. Most issues are A for the local slice **and** C for final
acceptance; the blocker column names what still gates closure.

| Issue | Title | Category | Still blocked on (exact input, from whom) |
|---|---|---|---|
| #400 | Research experiment registry | A + C | Independent model/registry review + production deployment evidence (independent reviewer; operator) |
| #399 | Operational command centre | A + C | Deployed unified dashboard with RBAC/trace correlation verified on independent host (operator + independent reviewer) |
| #397 | Distributed state reconciliation | A + C | Cross-node convergence evidence from independent hosts, not one process (operator, ≥2 hosts) |
| #396 | Liquidity intelligence | A + C | Licensed real spread/depth source + entitlement evidence (vendor/licence holder); stale-data gate proof on real feed |
| #395 | Portfolio attribution | A + C | Reconciliation against canonical paper ledger on deployed system + independent review (operator + reviewer) |
| #394 | Shadow trading engine | A + C | Sustained shadow-vs-paper comparison evidence on deployed system (operator) |
| #393 | Model drift monitor | A + C | Independent model-risk review of thresholds/quarantine policy (independent reviewer) |
| #392 | Feature store and lineage | A + C | Licensed dataset provenance + training-serving consistency evidence in deployment (data licence holder; operator) |
| #391 | Signal conflict resolver | A + C | Independent risk review of conflict policy/priorities (independent reviewer) |
| #389 | Execution transaction cost analysis | A + C | Real paper-fill dataset from deployed paper broker for arrival-price attribution (operator); no live fills |
| #388 | Portfolio stress testing | A + C | Independent risk sign-off on scenario library and loss limits (independent reviewer) |
| #386 | Global market calendar | A + C | Licensed exchange schedule/holiday/DST/halt verification per venue (schedule data licence holder) |

No issue in this set is a pure master tracker (D); none is closable by docs
alone (pure B). This file is the B-type reconciliation for the set.

#389 round-5 slice (branch `r5/389`, base `33f07a2`): side-aware
`execution_sim` shortfall (sell improvement no longer reported as cost),
notional-weighted `analyze_execution_quality` with per-instrument buckets and
arrival-quote spread/impact + fee decomposition (missing fees/quotes are
unknown with coverage counts, never zero), strict-type research/prod
square-root estimators with cost decomposition and participation>ADV
extrapolation flag, and canonical-ledger TCA totals/per-side instrument
buckets, decomposition-coverage flags and fill/order consistency checks.
Regression suite: `services/quant-api/tests/test_r5_389_tca.py`. This does
not close #389: closure still needs a real paper-fill dataset from a
deployed paper broker (operator), independently verified arrival benchmarks,
and independent verification; no live fills, `live_trading_authorized=false`.

## Verification (merged)

Focused suites merged with #559: `services/quant-api/tests/test_advanced_market_services.py`,
`services/quant-api/tests/test_advanced_attribution_stress_drift.py`, and
`services/quant-api/tests/test_advanced_registry_reconcile_calendar.py`, plus
`services/quant-api/tests/test_research_lab_imports.py` from #555. CI was
verified green (python/rust/web) on the merged PRs on 2026-12-21. That is
not independent acceptance: every issue above stays open for the external
remainder named in the table.

## Round-5 #393 re-audit (base `33f07a2`)

Constant-baseline PSI collapse fixed (quantile edges all equal the constant,
so an upward-shifted candidate scored PSI 0.0 and never quarantined);
moderate drift (PSI > 0.1) now raises warning alerts without quarantine,
critical drift (PSI > 0.25) still quarantines and blocks prediction
(policy `snapshot-psi-and-candidate-mse-v2`, v1 reports still validate).
Resealed report/quarantine records must now be internally consistent
(alerts/flags/quarantine agree with claimed metrics and thresholds), and
research/prod PSI rejects coerced/non-numeric input and never recommends
quarantine below the 8-row minimum sample. Closure still requires the
independent model-risk review named above; no gate ticked, paper-only.
