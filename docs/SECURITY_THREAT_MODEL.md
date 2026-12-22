# Platform security threat model (#380)

Status: **internal inventory, NOT COMMISSIONED review.** This document maps
the whole platform's attack surface to controls that exist in this repo so an
independent auditor can scope work against it. It is not a penetration test,
not an independent audit, and not release signoff. `live_trading_authorized`
is `false`; every execution path is PAPER-ONLY. The P2P transport detail
lives in `docs/P2P_TRANSPORT_THREAT_MODEL.md`; this file covers the surfaces
that document does not: quant-api, web dashboard, native feed, risk kernel,
and the CI/supply chain. Referenced paths are machine-checked by
`services/quant-api/tests/test_security_verification_380.py` so this map
cannot silently rot.

## Assets

- Operator identity and session material (admin/trader/analyst/auditor).
- P2P peer identity keys, transport keys, revocation authority key.
- Paper ledger, order intents, and risk limits (integrity, not funds: no
  live broker/exchange credentials exist by design).
- Market-data provenance and audit evidence chains.
- CI credentials and dependency supply chain (the path to shipping code).

## Surfaces, threats, existing controls

| Surface | Principal threats | Controls in repo |
|---|---|---|
| quant-api HTTP (`services/quant-api/src/osiris_api/control_plane/identity.py`) | Credential stuffing, session replay, privilege escalation across admin/trader/analyst/auditor, MFA bypass | TOTP enrollment with replay rejection, opaque expiring sessions, exact-match role grants, deny-by-default route gating; regression tests in `services/quant-api/tests/` |
| Secrets (`services/quant-api/src/osiris_api/control_plane/secrets.py`, `docs/SECRETS_AND_KEY_MANAGEMENT.md`) | Plaintext secrets in logs/artifacts, placeholder credentials accepted as real | Versioned key ring, placeholder rejection, log redaction helper, `scripts/scan_committed_secrets.py` in CI |
| P2P node (`services/p2p-node/src/wire_decode.rs`, `docs/P2P_TRANSPORT_THREAT_MODEL.md`) | Malicious peer frames, replay, revocation forgery, relay metadata exposure, resource exhaustion | Signed strict-mode GossipSub, fail-closed wire screens shared by handlers/fuzz/property tests, size caps, connection limits, allowlist/revocation overrides |
| Web dashboard (`apps/web/src/paperSignal.ts`) | XSS via market/pipeline payloads, viewer/balance confusion, credential leakage to browser storage | Typed payload validation, fail-closed rendering on malformed/denied payloads, no live-trading activation path in UI |
| Native feed (`crates/native-feed/src/lib.rs`) | Malformed binary ticks (NaN/Inf/oversize), ring overwrite corrupting the tick stream | Fixed 28-byte frame with finite/range validation, bounded SPSC ring that rejects instead of overwriting; property tests in the same file |
| Risk kernel (`crates/risk-kernel/src/lib.rs`) | Limit bypass via gross/net inconsistency, non-finite inputs, platform primitive failure | Fail-closed limit checks mirrored with Python risk path, gross-exposure invariant regressions |
| Audit evidence (`services/quant-api/src/osiris_api/audit_evidence.py`, `docs/SECURITY_AND_DATA_INTEGRITY.md`) | Tampered or fabricated evidence accepted as review/signoff | Hash-chained audit records, intake validators that never self-verify (`scripts/check_external_crypto_review_intake.py`, `scripts/security_audit_intake.py`) |
| CI / supply chain (`.github/workflows/dependency-security.yml`) | Vulnerable or unpinned dependencies/actions, advisory evidence going stale | `scripts/scan_dependency_advisories.py`, `scripts/generate_dependency_sbom.py`, `scripts/verify_dependency_sbom.py`, action-pin and secret scans; `docs/release-gate-status.json` stays fail-closed |

## Fuzz and property coverage (internal, repeatable)

- libFuzzer harnesses for every gossip wire decoder plus the topic dispatch
  itself: `services/p2p-node/fuzz/fuzz_targets/` with seed corpus under
  `services/p2p-node/fuzz/corpus/`. `scripts/run_p2p_wire_fuzz_smoke.py`
  fail-closes on harness/manifest/corpus drift and its default run executes
  no fuzzer; a short smoke is explicitly not a campaign.
- Deterministic property/mutation regressions that run in normal test
  suites: `services/p2p-node/tests/wire_decode_property.rs`, the
  `crates/native-feed/src/lib.rs` property tests, and
  `services/quant-api/tests/test_security_team2_373_374_380.py` (seeded
  mutations of the secret-redaction and IAM parsers, encoded-secret
  renderings, escalating MFA lockout, and a route-level RBAC drift guard
  over `services/quant-api/src/osiris_api/control_plane/api.py` and
  `services/quant-api/src/osiris_api/admin_routes.py`).

## Residual risk and external remainder (#380 stays open)

- No independent auditor has been commissioned; no penetration test has been
  performed against a deployed instance; no signed report exists. Internal
  tests above reduce known-bug surface and are the intake bundle, not a
  substitute.
- Fuzzing so far is harness + seeds + short smoke + property regressions,
  not a sustained campaign with retained corpus and coverage numbers.
- Default P2P process settings are not default-deny (see
  `docs/P2P_TRANSPORT_THREAT_MODEL.md`); a hardened deployment profile is an
  operator decision, and key custody/rotation on real hosts is unattested.
- Closure requires the owner to commission the audit per
  `docs/external-packets/323-380-reviewer-commissioning-packet.md`, receive
  the signed report with findings/retest, verify reviewer identity and
  signature out of band, and record the intake via
  `scripts/security_audit_intake.py`. A valid intake alone never closes
  #380 and never authorizes live trading.
