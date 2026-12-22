# Paper-only release signoff — signer template (#371)

> **BLANK / UNSIGNED.** Nobody has signed anything by virtue of this file.
> The decision ledger, evidence-record requirements, and safety posture
> already exist in `docs/release/paper-only-signoff.md` (all PENDING) and
> are not repeated here. This template is only the per-signer block that
> ledger's §4 placeholders lack. One block per signer; a signer signs only
> for the scope they personally reviewed. No block may be pre-filled,
> back-dated, or signed by the author of the work under review.
> Signing never authorizes live trading: `live_trading_authorized=false`.

## Signer block (copy per signer)

- Role / gate(s): ☐ T06 crypto review ☐ security/operations ☐ feed rights
  (T09) ☐ model risk (T11/T12) ☐ risk governance (T13) ☐ paper OMS/accounting
  (T14/T15) ☐ DR/operations (T17/T18) ☐ paper-only release decision (T20)
  ☐ other: __________
- Signer name: ____________________  Organization: ____________________
- Independence from the work reviewed (relationship disclosed): __________
- Candidate commit SHA reviewed (40 hex): ____________________
- Scope actually reviewed (narrow; list exclusions): ____________________
- Evidence examined (artifact names + SHA-256 of bytes + retention location;
  run URLs alone are insufficient): ____________________
- Findings / conditions / residual risks: ____________________
- Unresolved critical/high items in my scope: ______ (state 0 explicitly if none)
- Decision: ☐ approved for paper-only operation within stated scope
  ☐ conditional (conditions + expiry: __________) ☐ rejected ☐ abstain
- I understand this does not authorize live broker/exchange orders and does
  not certify scopes outside the one stated above. ☐ acknowledged
- Signature (or verifiable signed-report reference): ____________________
- Date (UTC): __________

## Assembly checklist (release owner; blank until all genuinely done)

- [ ] Every §4 role in `docs/release/paper-only-signoff.md` has a completed
      block above, or an explicit recorded waiver by the release decision
      maker (a missing block is a blocker, not an implicit pass)
- [ ] All blocks reference the **same** candidate SHA, or delta assessments
      are attached for any that differ
- [ ] Every cited artifact hash was recomputed from downloaded bytes
      (`sha256sum`), not copied from CI metadata
- [ ] `python3 scripts/check_release_gate_status.py` run and output retained
      (default mode reports inventory consistency; `--strict` must fail
      until every gate is genuinely Implemented with evidence)
- [ ] Gate inventory (`docs/release-gate-status.json` + Markdown report)
      updated only in a separate evidence PR citing these blocks
      (checker-enforced since #371 hardening: T06/T09/T18/T20 cannot be
      marked Implemented without an `independent_signoff` record binding
      reviewer, organization, candidate_commit from evidence_commits,
      artifact_sha256 of downloaded bytes, `approved_paper_only` decision
      and a past ISO date; placeholder/self signoffs are rejected)
- [ ] Signed originals retained in operator-controlled storage; repo holds
      references + hashes only, no private identity documents

T20 stays Remaining until assembly is complete and independently verified.
