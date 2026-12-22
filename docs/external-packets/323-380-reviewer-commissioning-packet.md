# Reviewer commissioning packet — #323 (crypto) and #380 (security audit)

> **BLANK / NOT COMMISSIONED.** No reviewer has been appointed by this file.
> Scope text already exists — do not rewrite it here:
> `docs/security-review-commission-scope.md` (statement of work),
> `docs/P2P_REVIEWER_SCOPE_PACK.md` (what to read/inspect, rerun commands),
> `docs/security-reviewer-intake-checklist.md` and
> `docs/release/T06_EXTERNAL_CRYPTO_AUDIT_INTAKE.md` (deliverables + gate).
> This packet is only the fill-in engagement form those docs lack.

## A. Engagement record (one per reviewer; #323 and #380 may be one firm, two scope lines)

- Issue(s) covered: ☐ #323 crypto/operational-security ☐ #380 security audit/fuzz/pen-test
- Reviewer organization: ____________________  Named lead: ____________________
- Qualifications relevant to scope (link, not assertion): ____________________
- Independence attestation: reviewer is not an author of the reviewed code ☐ yes ☐ no
- Conflicts of interest disclosed: ____________________ (write "none" explicitly if none)
- Contract / engagement reference (kept privately, reference only): ____________________
- Fee basis and who pays: ____________________  Start: __________  Report due: __________
- Disclosure rules agreed (private report / public summary / embargo): ____________________
- Secure contact + report delivery channel: ____________________
- Reviewed commit SHA (40 hex, frozen): ____________________
- Lockfiles / binary provenance handed over: ☐ `services/p2p-node/Cargo.lock`
  ☐ quant-api lockfile ☐ build instructions ☐ threat model
  (`docs/P2P_TRANSPORT_THREAT_MODEL.md`) ☐ key-rotation runbook
  (`docs/P2P_KEY_ROTATION_REVOCATION_RUNBOOK.md`)
- Access granted (read-only clone / tarball / on-site): ____________________
  Active-testing permission, if any, and its limits: ____________________
- Explicit non-goals agreed: no live broker/exchange access, no real
  credentials, PAPER-ONLY, synthetic identities only. ☐ agreed

Candidate-selection checklist (owner initials each): ☐ cryptography track
record verifiable outside this repo ☐ libp2p/Noise/X25519 familiarity for
#323 ☐ fuzzing/pen-test track record for #380 ☐ independence checked against
commit authorship ☐ report will be signed and reference the frozen SHA
☐ retest of critical/high findings included in fee/scope.

## B. #380 scope line (distinct from #323 — do not let one report silently cover both)

- Threat model reviewed: `docs/P2P_TRANSPORT_THREAT_MODEL.md` at SHA __________
- Fuzz campaign: targets __________ tool __________ total CPU-hours __________
  corpus retained at __________ (hash: __________)
  Note: `python3 scripts/run_p2p_wire_fuzz_smoke.py --execute --seconds <n>`
  is a short smoke, explicitly **not** a campaign; `--require-execution`
  fails unless a fuzzer actually ran. A campaign record must state duration
  and coverage, not cite the smoke.
- Dependency audit rerun at frozen SHA: ☐ `python3 scripts/check_p2p_known_vulnerable_locks.py services/p2p-node/Cargo.lock`
  ☐ `python3 scripts/scan_dependency_advisories.py` (check `--help` first)
- Pen-test surface (admin API / dashboard / P2P admission / relay): __________
- `python3 scripts/security_audit_intake.py` with no argument reports
  NOT COMMISSIONED and exits 2; with an intake JSON it validates shape and
  consistency only (fuzz campaign vs smoke, pen-test record, dependency
  rerun, signed-report reference). It verifies no identity or signature
  and is not intake evidence by itself.

## C. Deliverable acceptance (owner completes on receipt — blank until then)

- Signed report received: ☐  Date: __________  SHA-256 of report bytes: __________
- Report names reviewer, org, scope, methodology, exclusions, frozen SHA: ☐
- Findings by severity: critical ____ high ____ medium ____ low ____
- Unresolved critical/high count: ______ (must be 0 for unconditional approval)
- Remediation matrix: finding → fix commit → regression test → independent retest ☐
- Reviewer decision: ☐ approved ☐ approved_with_remediation ☐ rejected
- Intake JSON written and checked:
  `python3 scripts/check_external_crypto_review_intake.py path/to/intake.json`
  (shape/consistency only — does not verify the signature or independence;
  approval declarations must include the dated review record, signed report
  plus finding register artifacts, full scope lines, and per-finding
  remediation commit + retest for mitigated critical/high findings, and
  must not carry placeholder/example values)
- Vendored-crate disposition handed to the reviewer:
  `services/p2p-node/vendor/netlink-packet-core/VENDOR.md` + `SHA256SUMS`,
  verified by `python3 scripts/check_t01_residual.py` (hash agreement only;
  upstream comparison is the reviewer's job)
- Evidence record per `docs/evidence/independent-review.schema.json`
  retained at `docs/evidence/captured/independent-review.json`: ☐
- Owner verification of reviewer identity + signature, method: __________
- `live_trading_authorized` remains `false` after this review: ☐ confirmed

Gate note: T06 stays Remaining until all of §C is genuinely complete and a
separate evidence PR updates the gate inventory. An approved review alone
never authorizes live trading.
