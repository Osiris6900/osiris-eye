# External-blocker packets — index

> **Status: BLANK / UNSIGNED templates only.** Nothing in this directory is
> evidence, a review, a signoff, an entitlement, or acceptance of any gate.
> Every packet is an empty form for a named human to complete outside this
> repository's automation. `live_trading_authorized=false` and PAPER-ONLY
> remain in force regardless of anything filled in here. Filling in a form
> never by itself moves a gate in `docs/release-gate-status.json`; that
> requires retained, independently verifiable artifacts plus a separate
> evidence PR (see `docs/release/paper-only-signoff.md` §5).

These packets fill only the gaps left by existing docs. They link to, and do
not duplicate, the scope/checklist/runbook material already in the tree.

| Blocker | Existing material (use first) | Packet here (the gap it fills) | Human action still required |
| --- | --- | --- | --- |
| #323 independent crypto reviewer | `docs/security-review-commission-scope.md`, `docs/security-reviewer-intake-checklist.md`, `docs/release/T06_EXTERNAL_CRYPTO_AUDIT_INTAKE.md`, `docs/P2P_REVIEWER_SCOPE_PACK.md`, `docs/evidence/independent-review.schema.json`, `scripts/check_external_crypto_review_intake.py` | `323-380-reviewer-commissioning-packet.md` — fill-in engagement form | Owner selects, contracts and pays an independent reviewer; reviewer signs a report |
| #380 security audit / fuzz / pen test | `docs/P2P_TRANSPORT_THREAT_MODEL.md`, `docs/P2P_PRELIMINARY_SECURITY_REVIEW.md`, `scripts/run_p2p_wire_fuzz_smoke.py`, `scripts/security_audit_intake.py` | same packet, §B (separate scope line from #323) | Owner commissions audit/fuzz campaign; auditor delivers findings + retest |
| #366 / #405 second-host P2P acceptance | `docs/P2P_TWO_MACHINE_TEST_RUNBOOK.md`, `docs/P2P_OUTAGE_LOAD_ACCEPTANCE.md`, `docs/P2P_CROSS_HOST_E2EE_ACCEPTANCE.md`, `docs/evidence/independent-host-soak.schema.json`, `scripts/run_p2p_soak.py` | `366-405-second-host-acceptance-runbook.md` — topology matrix + evidence bundle manifest | Owner provides ≥2 independently administered hosts (ideally 3 + relay) and runs the matrix |
| #322 / #379 DR two-machine | `docs/operator-evidence-runbook-t18-t19.md`, `docs/PAPER_HA_FAILOVER_RUNBOOK.md`, `docs/PAPER_SERVICE_RECOVERY_ACCEPTANCE.md`, `docs/evidence/deploy-recovery.schema.json`, `scripts/run_paper_dr_exercise.py` | `322-379-dr-drill-worksheet.md` — timed RTO/RPO fill-in worksheet | Owner provides a second host + backup custody and runs a real failure drill |
| #369 model-risk / blinded holdout | `docs/MODEL_RISK_REVIEW_PACK.md`, `docs/MODEL_RISK_GOVERNANCE.md`, `docs/MODEL_OOS_HARNESS.md`, `scripts/build_model_risk_review_pack.py` | `369-model-risk-holdout-signoff.md` — holdout custody protocol + signer form | Independent custodian withholds labels; independent reviewer + risk owner sign |
| #371 release signoff | `docs/release/paper-only-signoff.md` (decision ledger, all PENDING) | `371-release-signoff-template.md` — per-signer signature blocks | Each named independent signer signs for their scope only |
| #370 paper-broker reconciliation | `docs/GHOST_KEYLESS_BROKER_OPTIONS.md`, `docs/IBKR_PAPER_MARKET_DATA.md`, `docs/evidence/oms-reconciliation.schema.json` | `370-paper-broker-reconciliation-worksheet.md` | Owner supplies an authorized paper/sandbox account; operator runs reconciliation |
| #364 legacy import decision | `docs/workstreams/CANONICAL_PAPER_ACCOUNT.md` (import explicitly undecided) | `364-legacy-import-decision-record.md` | Owner decides import / archive-only / discard, with reconciliation evidence if importing |
| Vendor entitlements #386 / #392 / #396 / #377 | `docs/release/T09_VENDOR_RIGHTS_CHECKLIST.md`, `docs/evidence/feed-licence-signoff.schema.json`, `scripts/check_vendor_entitlement_evidence.py` | `vendor-entitlement-request-checklist.md` — per-issue data-rights request form | Owner contracts each vendor; legal/compliance reviewer confirms rights in writing |

| Token rotation / calendar coverage expiry | `docs/SECRETS_AND_KEY_MANAGEMENT.md` (key ring), `scripts/token_rotation.py` | `token-rotation-calendar-ops-runbook.md` — rotation order, verification, rollback, XNYS/NSE coverage-end refresh | Operator rotates values in the secret store and refreshes calendar sources before 2026-12-31 |

## Rules for every packet

1. Copy the packet, fill the copy, keep the blank original blank. Never edit
   a template in place to look completed, and never back-date.
2. Record the exact 40-character commit SHA the work was done against.
   Work against a different SHA needs a written delta assessment.
3. Hash every retained artifact with SHA-256 over the actual bytes
   (`sha256sum <file>`); a run ID or filename is not a digest.
4. No secrets, credentials, account numbers, private keys, operator identity
   or host addresses in anything committed. Keep contracts and signed
   reports in operator-controlled storage; commit only references + hashes.
5. A checker script exiting 0 validates shape/consistency only. It does not
   verify independence, signatures, entitlements, or host separation.
6. Preserve negative results. A failed run is evidence too; do not delete it
   and re-run until green without recording the failures.
