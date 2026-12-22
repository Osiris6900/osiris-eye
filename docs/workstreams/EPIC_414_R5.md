# #414 platform expansion — round-5 re-audit (base main 33f07a2)

Paper-only, `live_trading_authorized=false`. No billing/payments, no live
venue/broker connection, no fabricated evidence/entitlements/signoffs.
Round-2 `EPIC_DECOMPOSITION_R2.md` + round-3 gated routes already cover
derivatives pricing/Greeks and tenancy; PRs #572–#576 (p2p/quant/kernel/
web/CI) are not duplicated — this slice adds only a new pure primitive
module, deliberately not wired into `research_lab/router.py` (touched by
#573/#574; wiring is a follow-up after those merge).

New: `research_lab/platform414.py` + `tests/test_epic_platform_414_r5.py`
(11 tests). All fail-closed on malformed/stale/unentitled input.

| # | Package | Status after r5 | Precise external remainder |
|---|---|---|---|
|1|Exchange/broker sandbox|Primitive: capability matrix (live/withdrawals denied), connect/disconnect, seq gap/duplicate → resync_required. Existing `ibkr_adapter.py`/`market_connectivity.py`.|Owner-supplied sandbox credentials + real venue session evidence.|
|2|Derivatives|BS/Greeks/parity/IV (r2, gated r3) + futures initial/maintenance margin, margin-call, expiry cash settlement.|Licensed derivatives data + venue margin schedule.|
|3|Cross-market arbitrage research|Sync-skew, fee+FX net edge, executable-depth check; `executable_claim=false`.|Synchronized licensed multi-venue feeds; venue access for any executability claim.|
|4|Alternative data|Entitlement + provenance + point-in-time (`available_at<=as_of`) admission gate.|Owner executes vendor licences; real catalog entitlements.|
|5|Market regime|4 labels (trending/ranging/volatile/crisis) + causal OOS stress scoring. Existing `regime_diagnostic/regime_oos`.|Independent OOS validation signoff on licensed data.|
|6|Execution simulator|Queue-ahead, partial fills, limit book walk, impact, cancel-before-fill race. Existing shadow/depth execution.|Calibration vs licensed venue/book data; paper-broker comparison (#370).|
|7|Treasury|Paper cash/collateral/funding/settlement ledger, idempotent refs, reconciliation mismatch report.|Banking/broker relationships + legal (owner); real settlement out of scope paper-only.|
|8|Multi-tenancy|Done r2/r3: isolation, scoped keys, quotas, audit, gated routes.|Persistence/API wiring into product + tenant onboarding decision; no billing attached.|
|9|IAM|RBAC/MFA/session (existing) + key-rotation-due (unknown age fail-closed), privileged-access stale/unreviewed review.|Real IdP + MFA enrolment for named users (owner).|
|10|Regulatory compliance|Report-only surveillance (existing) + retention/legal-hold report, `legal_determination=false`.|Jurisdiction legal review + KYC/AML provider (counsel/owner).|
|11|Billing|**Not implemented, deliberately** (no metering-to-charge, invoices, payments).|Owner decision + payment-provider account + separate approval.|
|12|Deployment/release|Fail-closed gate (existing) + progressive rollout steps/rollback on error budget, unsigned-artifact hold, SHA-256 manifest verification.|Signing keys + staging/prod environments (owner); no cloud spend authorized.|
|—|Model governance (cross-cutting)|Gate: OOS + leakage + drift PSI + independent approval, else safe-disable.|Independent model validation signoff (human reviewer).|

Close-ready: **NO.** 11/12 packages now have in-repo primitives (billing
intentionally absent), but every package retains an external acceptance
gate above; no epic checkbox is ticked by unit tests.
