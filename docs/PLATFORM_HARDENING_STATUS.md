# Platform hardening status (#373–#384 subset)

Reconciled 2026-12-21 against `dd818e4` (#553); merged-state update the
same day: the `ws/platform-hardening` changes are now on `main` via PR #560
(merge commit `83763fce0cb02e5225390d63c3c27d9f1260e7a4`, superseding #558),
with the research-lab import/journal/socket fixes in PR #555
(`079a3fc33065a9b7bbae4e4f827aacfdc51aa73a`). "Branch change" below therefore
means "merged change". Merging and green CI do not satisfy the
external/human remainder, tick any gate, or close any issue. This document
maps each issue to code that actually exists, what changed, and what still
needs external/human evidence. It is a
status record, not evidence: internal tests do not equal an external
security review, a production deployment, legal/compliance sign-off, or
a two-host DR acceptance. Paper-only throughout;
`live_trading_authorized` stays `false` everywhere.

## Correction to the 2026-12-19 status comments

The comments on #373/#374/#377/#378/#381/#382/#383/#384 said a primitive
was "implemented in `src/osiris_api/research_lab/` with tests + endpoint".
At `dd818e4` that was not true as shipped: seven research-lab modules
(`clock`, `compliance`, `deploy`, `iam`, `quality`, `secrets`, `tca`)
used `Dict` without importing it, so importing the package — and
`main.py`'s research-lab router include — raised `NameError`, and both
research-lab test files errored at collection. PRs #555/#560 fix the
imports and harden the primitives (below); the issues still remain open
for the production/independent-evidence reasons in the last column.

## Per-issue map

| Issue | Existing implementation (pre-#560) | Merged change (#560) | Still blocked on (external/human) |
|---|---|---|---|
| #373 IAM | `control_plane/identity.py` (TOTP enrollment, replay rejection, opaque sessions, known-role enforcement); research-lab `iam.can` stub | Exact-match grants (bare-string grants no longer substring-match), admin/trader/analyst/auditor action matrix, MFA+expiry session gate, `/iam/authorize` | Production deployment of the identity service + independent evidence that server-side RBAC is enforced on every route. R5 #373 slice (local, unmerged): non-development `OSIRIS_ENV` (staging/qa/typos) without `OSIRIS_API_TOKEN` now 503s instead of serving unauthenticated, weak/placeholder API and admin tokens are rejected as misconfiguration, control-plane auth precedes query validation (401 not 422), IAM session max-age capped at 3600s, `POST /control-plane/auth/logout-all` revokes all of an actor's sessions; tests `test_iam_373.py` (24). Still not prod deployment or independent evidence. Team2 slice: MFA lockout now escalates (300s doubling to a 3600s cap across consecutive lockouts, reset on success), the market-data websocket refuses weak/placeholder tokens exactly like the HTTP middleware, and `iam.authorize_session` combines the RBAC matrix with the MFA/freshness session gate so a caller cannot wire half of it; route-level RBAC drift guard in tests |
| #374 Secrets | `control_plane/secrets.py` (versioned key ring, Vault KV-v2 client, placeholder rejection); `scripts/scan_committed_secrets.py` | Presence audit fails closed on blank/placeholder values; log-line `redact()` helper; Rust parity | Real credential/key inventory + rotation evidence from the operator; encryption-at-rest attestation for the deployed host. No real secrets belong in this repo. Team2 slice: central redaction now covers `master/signing/encryption/access/hmac_key=`, `otp=`/`totp_seed=`/`auth=` inline shapes, hyphenated secret keys in `redact_obj`, truncated PEM bodies, the committed-secret scanner's token prefixes, and URL/base64/hex/JSON-encoded renderings of a configured secret; already-redacted values no longer re-redact |
| #377 Data quality | `feed_quality_gate.py`, `market_data_quality` tests, `DATA_QUALITY_CLOCK_GUARD_PHASE1.md`; research-lab `quality.score` stub | Duplicate/conflicting identity detection, future-timestamp and non-finite/boolean value rejects, optional provenance gate | Acceptance against a real (licensed/keyless) feed with provenance, not fixtures |
| #378 Time sync | `control_plane/clock.py` + `clock_ordering.py` (drift gate, monotonic per-origin ordering), `CLOCK_DRIFT_ORDERING.md` | Parsed-timestamp sequencing (missing/naive time is a violation), `seq` monotonicity, skew gate, `/clock/sequence` | Cross-node acceptance on two physical hosts with measured drift |
| #379 DR | `scripts/encrypted_backup.py` (AES-256-GCM backup/restore/verify, fail-closed), `scripts/run_encrypted_dr_drill.py` (single-host drill, measured local RTO/RPO, wrong-key rejection), `scripts/verify_encrypted_dr_artifacts.py`, `run_paper_dr_exercise.py` (single-runner SQLite drill), `dr_recovery_evidence.sh` (non-destructive hash check only), local hash-verify evidence 2026-12-19 (`docs/workstreams/evidence/dr-local-20261219-1610.md`) | Team5 Ops slice: SQLite sources are snapshotted via the online-backup API (raw main-file bytes silently missed committed WAL rows), strict typed backup header + exact payload length, no-overwrite atomic write via `link()` (no replace race), key file opened `O_NOFOLLOW` with fstat permission/bounded read, NaN RTO/RPO and declared targets rejected in drill + artifact verifier | Two-physical-machine encrypted backup/restore drill with measured RTO/RPO against pre-agreed targets, independently hosted + reviewed. Local single-host drill / local hash match is not this |
| #380 Security verification | Internal audit pack 2026-12-19 (`security-internal-20261219-1610.md`: cargo/pip/npm + SBOM status), `docs/security-review-commission-scope.md` (draft, no reviewer appointed), fuzz targets under `services/p2p-node/fuzz` | R5 slice: platform threat model `docs/SECURITY_THREAT_MODEL.md` (machine-checked references), gossip-dispatch fuzz target + seed corpus + harness-drift guard, deterministic wire/native-feed property tests, `scripts/security_audit_intake.py` fail-closed intake validator (was print-only stub; no-arg = NOT COMMISSIONED, exit 2). Nothing here is a review | Independent external auditor: commissioned scope, sustained fuzz campaign, penetration test, signed report + owner identity/signature verification. Internal tooling is the intake bundle, not a substitute |
| #381 Strategy lifecycle | `model_release_gate.py`, experiment registry, shadow services; research-lab `lifecycle` + `strategy_registry` | Promotion draft→backtest→shadow→paper enforced (direct backtest→paper illegal); pinned versions only (floating aliases like `latest` rejected); approver distinct from requester; immutable (strategy, version) → artifact/config digest registry; promotion gated on backtest/shadow evidence digests, not caller booleans; one paper version per strategy; rollback only to a previously-paper, non-retired version with distinct approver + reason; hash-chained audit log of allowed and denied attempts (`verify_audit`) | Production model registry deployment (durable store, RBAC-wired routes) + approval-process evidence from a human risk owner; evidence-digest contents still need genuine backtest/shadow artifacts behind them |
| #382 Capital allocation | `paper_capital.py` (canonical paper book vs stored limits, drawdown); research-lab `capital` stub | Cap is a ceiling — renormalization that handed 0.6/0.4 strategies 50% each at a 0.4 cap removed; aggregate-exposure and drawdown-stop guards; invalid input rejected | Paper-book limit sign-off by the operator; no live capital exists or is authorized |
| #383 Compliance | `paper_surveillance.py` (journal surveillance, review flags only); research-lab `compliance` stub | Empty/invalid evidence is `review_required`, never `clear`; burst = 5 events in-window; unknown-jurisdiction flag. Round-5 slice: unstated jurisdiction is never `clear` (compliance + phase7 surveillance), cancel ratio is per account/symbol group and overall (clean names cannot dilute a pattern; cancels without submits flag; `>=` threshold), wash/self-match indicator, out-of-order/duplicate/invalid-field evidence flags, SHA-256 evidence digest binding each report to its inputs, paper-journal report bound to the verified audit-chain head with empty journal = `insufficient_evidence` and unknown order states/invalid fills = `unavailable`, tenancy access log hash-chained (`seq`/`prev_hash`/`entry_hash`, every decision incl. denials recorded, `verify_audit_log()` detects edits/deletions and reports truncation) | Legal/compliance review for the relevant jurisdiction(s) by counsel; immutable/WORM evidence + access-log retention deployment evidence; jurisdiction rule sets beyond the known-jurisdiction gate |
| #384 Deployment | `control_plane/deployment.py` (signed canary, health checks, executable rollback), staging workflows | Gate requires rollback + armed kill switch; production requires signed release + passed canary + matching environment. Round-5 slice: kill switch rechecked before promotion (tripping mid-canary blocks promotion and rolls back), production health checks after promotion with automatic rollback, signed releases bound to `environment=production` with expiry (≤7d) and monotonic sequence (old signed releases cannot be replayed), distinct canary/production namespace+credential+health-URL required by the CLI, strict Kubernetes state/image validation (scaled-to-zero is not ready), gate defaults deny instead of assuming staging/armed, deploy-recovery plans must separate staging/production commands and evidence. Team5 Ops slice: non-finite (NaN) clock can no longer bypass signed-release expiry, corrupt rollout-state (promoted > claimed) denies before claim, rollback re-applies only targets actually applied to (untouched targets are state-verified, diverged ones rolled back), Kubernetes origin port + DNS-label namespace/deployment validation. #399 slice in the same change: stale (>5 min) or future peer telemetry is degraded/unknown instead of "recorded", a full 1000-row telemetry/metrics page fails closed instead of undercounting pending alerts, malformed OTLP spans and NaN clock fail closed. Operator config now required: `OSIRIS_RESEARCH_CANARY_NAMESPACE`, `OSIRIS_KUBE_CANARY_TOKEN_REF`, `OSIRIS_RESEARCH_PRODUCTION_HEALTH_URL`, `OSIRIS_RESEARCH_KILL_SWITCH_FILE` (content `armed`; anything else trips it) | Real staging/production separation with signed releases and a canary/rollback acceptance run on deployed infrastructure — fixture tests are not that evidence |

## Verification (merged #555/#560; re-run on main `83763fc`)

- `pytest tests/test_platform_hardening.py tests/test_research_lab.py
  tests/test_research_lab_batch2.py` — 41 passed (both research-lab
  files errored at collection before the fix).
- Wider relevant set (platform modules, clock ordering, feed quality,
  paper capital/surveillance, secrets, model release gate, prod
  services) — 190 passed, 1 failed:
  `test_loopback_sntp_probe_stays_unauthenticated` cannot `sendto` on
  loopback UDP in the sandbox (`PermissionError`); unrelated to these
  changes, which do not touch `control_plane/`.
- `import osiris_api.main` succeeds and exposes 21 `/research-lab/*`
  routes (it raised `NameError` via the research-lab include before the fix).
- Rust `platform.rs` parity changes are now compiled and tested
  locally: `cargo test --locked --manifest-path
  crates/risk-kernel/Cargo.toml` passes (24 tests). That first compile
  also exposed three pre-existing defects from the original
  `platform.rs` (#552, present at `dd818e4`): a `&&f64 - f64`
  subtraction in `quality_score`, `brinson`/`amihud` test functions
  shadowing the functions under test, and a Brinson assertion that
  expected the components to sum to zero instead of the 0.003 total
  active return. All three are fixed in merged #555/#560; no assertion was
  weakened (the Brinson test now pins each component exactly).

Team2 slice (#380, merged with #373/#374): deterministic property/mutation regressions for the redaction and IAM parsers (seeded, in the normal suite) plus the route RBAC drift guard; still not a fuzz campaign or pentest.

Team Security gap round (#373-#384, on main ff6ac5c): adversarial audit of
the merged slices found and fixed crash/clear-on-incomplete-evidence gaps -
huge-int crashes in IAM/clock/deployment gates, compliance digest crash on
mixed-type keys and incomplete fills reported clear, weak/placeholder-prefix
secrets counted present, data-quality identity casing splits, feed-gate
control-char identities, unbounded clock seq, repeated-byte backup keys,
registry zero-digest evidence and audit reason log injection, duplicate
capital position rows/keys, non-finite surveillance fills, same-namespace
canary/production targets, empty identity config digest, huge deploy
versions. Tests: test_security_team_373_384_gaps.py (11). Still internal
hardening only; every external remainder in the table above stands.
