# #323 Independent cryptography review — commissioning prep (unsigned)

> **UNSIGNED / NOT COMMISSIONED / NOT A REVIEW.** No reviewer is named,
> nothing here is a finding, signoff, evidence of acceptance, or a gate
> promotion. PAPER-ONLY: `live_trading_authorized=false`; no live
> broker/exchange access, no real credentials, synthetic identities only.

- Repository: `Osiris6900/osiris-eye`
- Issue / gate: #323 / T06 (Remaining; inventory 3 Implemented with
  evidence / 14 Partial / 3 Remaining, unchanged by this prep)
- Exact candidate commit for commissioning:
  `ff6ac5c27bf5690a080001d37738c00cf20eeabd`
  (re-freeze and record the exact 40-char SHA when a reviewer is actually
  commissioned; a different SHA needs a written delta assessment)

## Internal state the reviewer should retest (not independent evidence)

- Internal crypto review: 0 new Critical/High found internally. This does
  not substitute for the independent reviewer and must be retested.
- #736 (merge `b1dfcf4a12fbcf0960bb793394e8a5fc9cb783ba`): Rust
  attestation separator/control-character rejection plus tamper tests.
- #731 (merge `7dbadf1`): crypto audit prep in the recovery slice.
- Dependency advisory: OSV query 2026-12-22T11:47:48Z, 867 packages
  (704 crates.io, 139 npm, 24 PyPI), 0 findings, input hashes verified
  against the candidate commit (`docs/P2P_DEPENDENCY_ADVISORIES.json`).

## Scope to commission

P2P key establishment and rotation, recipient-only E2EE, relay trust
assumptions, replay/restart protection, identity and secret handling,
threat model, keyless ghost operation, supply chain and CI provenance,
negative tests, and incident handling. Start from
`docs/security-review-commission-scope.md`,
`docs/P2P_REVIEWER_SCOPE_PACK.md`,
`docs/security-reviewer-intake-checklist.md`, and
`docs/release/T06_EXTERNAL_CRYPTO_AUDIT_INTAKE.md` where present in the
candidate tree; the reviewer confirms the exact file list in writing.

## Deliverables required before T06 can move

1. Named independent reviewer/organization with conflict disclosure and
   verifiable qualifications (not an author of the reviewed code).
2. Scope and methodology bound to the exact candidate SHA above.
3. Findings with severity, remediation evidence, and retest results;
   unresolved Critical/High count stated explicitly.
4. Signed report or verifiable report reference (hash committed, signed
   original kept in operator-controlled storage), decision, and date.
5. Intake validation via the existing checker/intake path; checker exit 0
   validates shape only, never independence or signature authenticity.

Until all five exist, T06 stays Remaining and #323 stays open.
