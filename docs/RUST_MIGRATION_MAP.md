# Python -> Rust Migration Map (ranked)

Status: ranked migration map + one implemented slice (receipt claim,
§5). Base: `f55c3a9` (main). Companion audit:
`docs/RUST_TRUST_BOUNDARY.md` (finding IDs R/S/K/T/B below refer to it).
Owner direction: **core Rust, dimag (brain/research) Python** —
"kaun sa hissa python se rust me jana chahiye check karke badal do".
Scope invariant, unchanged: **PAPER-ONLY,
`live_trading_authorized=false`, fail-closed.** Nothing here authorizes
live trading, a live broker hostname, or weakening any gate.

Measured at base: quant-api 257 `.py` / ~66.3k LOC, `scripts/` 259
`.py` / ~42.1k LOC; Rust: p2p-node 50 `.rs` / ~17.6k LOC, risk-kernel
5 / ~2.0k, native-feed 2 / ~0.3k. The point is not to move LOC; it is
to move **authority**. Python stays the larger codebase by design.

## 1. The rule (verdict test)

> **Python proposes. Rust verifies and approves.**

A subsystem **moves to Rust** if it does any of: hold private/symmetric
secret material; verify a signature/HMAC as the authoritative check;
sole-approve an order, kill-switch release, model promotion, deploy, or
evidence bundle; talk to a broker/vendor with credentials; parse
untrusted wire/feed input whose acceptance gates an action; own the
durable ledger/replay decision.

A subsystem **stays in Python** if it is research, signals, features,
models, backtests, API contracts, dashboards, explanations, or
*proposals* with provenance. Python may run advisory checks for UX;
their result is never authority. Public-key verification may stay in
Python as defence-in-depth, with Rust as the authority that gates.

Verdicts: **MOVE** (authority to Rust), **SPLIT** (decision Rust,
presentation/proposal Python), **DELETE-DUP** (Python duplicate of a
Rust function; remove/quarantine), **STAY** (Python is correct home).

## 2. Already Rust (do not re-migrate; wire or delete the Python twin)

| Area | Rust home | State |
|---|---|---|
| P2P transport, E2EE, revocation, peer trust | `services/p2p-node/src/{e2ee,revocation,peer_trust,wire_decode}.rs` | Authoritative; Python `p2p_e2ee.py`/`p2p_identity.py` private-key helpers deleted to fail-closed stubs, only public-key verify/screening + registry remain (K5/K6 done; K7 replication/broadcaster still open) |
| Delivery-receipt verification + verified-receipt bridge | `delivery_receipt.rs`, `verified_receipt_bridge.rs` (AF_UNIX, `SO_PEERCRED`) | Authoritative; Python consumer is durable inbox, not verifier |
| Paper-signal HMAC/freshness verify | `paper_signal.rs` + `paper-signal-verify` bin, wired via `osiris_api/rust_trust_boundary.py` (digest-pinned, required-mode fail-closed) | Wired when configured; HMAC itself still to replace (S1, rank 3) |
| Risk kernel decision logic | `crates/risk-kernel/src/lib.rs` (`check_order`/`check_execution`) | **Mirror, not gate**: conformance vectors only; Python `risk.py` is runtime authority (R1, rank 1) |
| Attestation / identity-session primitives | `crates/risk-kernel/src/{attestation,identity_session}.rs` | Library; runtime attestation/session still Python (S2/S3) |
| Native market-data feed parsing + feed admission | `crates/native-feed/`, `crates/risk-kernel/src/feed_admission.rs` + `feed-admission-verify` bin | Rust print-admission vote wired via `osiris_api/feed_admission_rust.py` (digest-pinned, required-mode fail-closed, keyless licensed=false); entitlement/policy decision still Python (rank 8 partial) |
| Receipt -> paper-order claim decision check | `services/p2p-node/src/receipt_claim.rs` + `receipt-claim-verify` bin | **This slice (§5)** |

## 3. Ranked migration queue

Priority = trust impact if pointed at real money, discounted by
paper-only blast radius, then by how much later work it unblocks.
Each rank is independently shippable, paper-only, CI-green, with **no
Python fallback** for a Rust decision once wired (required mode).

| Rank | Subsystem (Python today) | Verdict | Why / acceptance |
|---|---|---|---|
| 1 | Risk approval + kill switch: `risk.py`, `paper_execution.py` (`authorize_paper_submission`, `submit_paper_order`, `set_kill_switch`), `paper_execution_gate.py`, `ghost_trade_router.py`, `paper_workflow.py`, `paper_kill_switch.py`, `integration_gate.py` kill env (R1–R7, T1–T5) | **MOVE** | Python sole-approves and can release the kill switch with a shared token. Rust risk daemon owns limits/exposures/PnL/freshness + one durable kill latch with epoch; Python proposes over AF_UNIX; approval = Rust-signed single-use token bound to intent hash. Accept: killing Rust rejects all submissions; replayed/expired token rejects; kill release needs risk_officer+MFA in Rust. |
| 2 | Key custody + secrets + TOTP: `control_plane/secrets.py` (key ring, `EncryptedSecrets`, evidence signing), `control_plane/identity.py` (TOTP seed decrypt/verify, session mint), `audit_evidence.py` signing key, `control_plane/custody.py` sign half (K1–K4, S3, S6) | **MOVE** | Whole key ring in API env/memory; verifier reconstructs private key. Rust (0600 file or KMS/HSM unwrap inside Rust) exposes sign/verify/seal/open operations; Python receives results/references only. Accept: no private/symmetric material in Python env; inline `OSIRIS_KEY_RING` source deleted. |
| 3 | Shared-secret attestations: `paper_integration.py` observation HMAC (S1), `integration_gate.py` four-role attestation HMAC (S2) | **MOVE** (replace scheme) | Verifier = signer; separation of duties is a forgeable string compare. Per-actor Ed25519, private keys outside Python, Rust actor registry + durable replay cache, no legacy HMAC fallback. Accept: quant-api env holds no signing secret; forged-actor and same-actor SoD attempts reject. |
| 4 | Broker/vendor credential gateway: `control_plane/broker.py` (Alpaca paper submit/cancel), `control_plane/vendors.py`, `control_plane/connections.py`, `market_routes.py` vendor bindings, `ibkr_adapter.py`, Vault client in `secrets.py` (B1–B5) | **MOVE** | Approval and credential use in one process, TOCTOU between approve and submit. Rust gateway consumes the rank-1 approval token atomically with submission to the fixed paper origin; vendor data returns as data, credentials never return. Accept: broker/vendor secrets absent from Python; token-consumption atomicity test. |
| 5 | Receipt -> ledger claim: `receipt_intent_trace.py` `claim_receipt_paper_order`, `paper_receipt_execution.py`, `receipt_replay_gate.py`, `recipient_receipt_ledger.py` | **SPLIT — implemented this slice (§5)** | Claim decision was Python-only. Rust now validates full claim material + replay/conflict decision; SQLite `BEGIN IMMEDIATE` stays atomic replay arbiter; trace/commit presentation stays Python. Next step: Rust-owned claim store when rank-1 ledger ownership lands. |
| 6 | Python P2P duplicates: `p2p_identity.py`, `p2p_e2ee.py`, `control_plane/replication.py` sign half, `network/p2p_broadcaster.py` trust claims (K5–K7) | **DELETE-DUP** | Library-only private-key handling duplicating p2p-node. **K5/K6 done**: `p2p_identity.py`/`p2p_e2ee.py` private helpers are fail-closed stubs, only public-key verify/screening + registry left in Python; `control_plane/replication.py` sign half and `network/p2p_broadcaster.py` (K7) still open. |
| 7 | Auth floor: `main.py` `require_api_token`, `ultra_fast_routes.py`, `admin_centre.py` `AdminAuth`, `paper_authority.py` writer token (S4, S5, S7) | **SPLIT** | **Python floor landed**: tokenless only in explicit dev env (unset fails closed), 16-char + placeholder/repeated-pattern token floor, API/admin shared-token misconfiguration rejects, session expiry/revocation + MFA replay covered by tests. Rust verification of admin/session/TOTP still open; RBAC policy tables may stay Python. |
| 8 | Untrusted-input parsing + feed admission: `p2p_ingestion.py`, `feed_admission.py`, `market_feed_gate.py`, `streaming_feed_gate.py`, `keyless_stream_validation.py`, `decimal_safety.py`, observation payload validation | **SPLIT** | **Partial**: Rust `feed_admission` strict print validation (bounds/freshness/provenance, keyless licensed=false) wired into keyless ingest via digest-pinned bridge, disagreement/required-unavailable rejects. Peer-envelope decode (`wire_decode.rs`) and entitlement decision still to move; Python keeps research-side normalization and display. |
| 9 | Audit signing: `audit_evidence.py`, `phase15_audit_chain.py`, `phase16_durable_audit.py`, `phase17_audit_checkpoint.py`, `phase18_audit_bundle.py`, `control_plane/custody.py` | **SPLIT** | Whoever compromises quant-api can sign a clean history. Rust signs checkpoints/bundles (with rank-2 custody); Python verifies with public key and displays. Hash-chaining of non-secret data may stay Python. |
| 10 | Durable paper ledger ownership: `durable_paper_ledger.py`, `paper_ledger_paths.py`, `paper_authority.py`, ledger halves of `paper_execution.py`, `data_store.py` authority rows | **MOVE** (with rank 1) | Two writers / opt-in fence = split-brain risk. Rust-owned store or single-writer Rust service; Python reads snapshots. Decide SQLite-sharing vs Rust store in rank 1; do not create a second writer meanwhile. |
| 11 | Model promotion / deploy approval: `control_plane/models.py` promote, `control_plane/deployment.py` deploy, `model_release_gate.py` | **SPLIT** | Already public-key verify (good pattern, K8). Rust becomes decision authority; Python keeps registry, evidence assembly, UI. |
| 12 | Legacy import + recovery apply: `legacy_paper_import.py`, DR restore apply paths | **SPLIT** | Import *proposal*/dry-run stays Python; apply-to-ledger decision and digest verification move with rank 10. Reviewer sign-off stays external, never fabricated. |

## 4. Stay in Python (brain) — with guardrails

| Subsystem | Verdict | Guardrail |
|---|---|---|
| Research lab (`research_lab/`, ~8.9k LOC), `research.py`, `research_cycle.py`, hypothesis ledger | **STAY** | Proposals carry provenance; no secrets, no approval. `research_lab/secrets.py` presence-only pattern is the model. |
| Backtesting / walk-forward / OOS (`backtesting.py`, `phase5_backtesting.py`, `walk_forward.py`, `model_oos_harness.py`, `ridge_oos_costs.py`) | **STAY** | Results are evidence inputs, never self-approval; promotion decision is rank 11. |
| Signals / models / features (`signal_conflict_resolver.py`, `neural_field.py`, `model_*`, `portfolio_construction.py`, `paper_strategy_pnl.py`, attribution/TCA) | **STAY** | Advisory only; a signal is a proposal to rank-1 Rust risk. |
| Market intelligence / watchers (celestial/ocean/macro/global/mesh/stream watch, `keyless_*` research, `public_market_data.py`, `universal_aggregator.py`) | **STAY** (data) / rank 8 (admission) | Keyless sources stay `licensed=false`, paper-only; entitlement/admission decision moves, collection/display stays. |
| API surface + dashboards (`main.py` routes, `admin_routes.py`, `paper_routes.py`, `market_routes.py` presentation, `apps/web`, angel-desktop) | **STAY** | Browser/API holds no secrets; auth verification is rank 7, credential use rank 4. |
| Paper OMS bookkeeping presentation (`paper_event_bus.py`, `paper_capital/collateral/attribution/surveillance/stress/convergence.py`, depth-execution simulation) | **STAY** (simulation) / rank 1+10 (approval+ledger) | Simulation economics stay Python; anything that *authorizes* or *durably records* a fill follows ranks 1/10. |
| Instrument master, calendars, corporate actions, data contracts | **STAY** | Reference data; digest/signing of published snapshots follows rank 9 if it gates actions. |
| `scripts/` checkers/evidence tools (~42k LOC) | **STAY** | A script may *request* a Rust signature; it may not load a production private key. Secret scanners and public-key verifiers are fine. |
| Control-plane workflow/presentation (`control_plane/api.py`, experiments, observability, drift/shadow, command centre) | **STAY** / ranks 2,7,11 for custody/auth/approval inside it | Split by function, not by folder: the folder contains both brain and trust code. |

Explicitly **not** migrating: research/model code to Rust for speed
alone, live trading, live credentials/hostnames, weakening paper-only
defaults. Speed work in Python (vectorize, cache) is fine; authority
work is Rust.

## 5. Implemented slice: receipt claim decision in Rust

Audit finding: upstream receipt verification was already Rust
(`delivery_receipt.rs` + `SO_PEERCRED` bridge), but
`claim_receipt_paper_order` — the decision that one verified receipt
mints at most one submitted paper order — was Python-only: Python
validated ids/fingerprint shape and Python decided replay/conflict.

Implemented, following the established digest-pinned verifier pattern
(`rust_trust_boundary.py`):

- `services/p2p-node/src/receipt_claim.rs`: pure Rust validation of the
  full claim material (exact field set, identifiers, sender≠recipient,
  hex64 envelope/fingerprint, `PAPER_INTENT_APPROVED` + BUY/SELL only,
  canonical amounts, receipt freshness window, paper-only flags),
  claim-digest binding over fixed-order material lines, and
  new/identical-replay/conflict decision. Unit tests: valid, replay,
  conflict (different trace and different fingerprint), tamper (8
  mutated fields), blocked/hold/live refusal, stale/future/self
  receipt, non-canonical amounts, unknown-field rejection.
- `services/p2p-node/src/bin/receipt-claim-verify.rs`: stdin JSON
  (≤64 KiB) -> one verdict line, exit 0/2/3, `live_trading_authorized:false`.
- `osiris_api/receipt_claim_rust.py`: material builder + identical
  digest encoding + digest-pinned subprocess bridge.
  `OSIRIS_RECEIPT_CLAIM_VERIFIER_BIN`/`_SHA256` configure it;
  `OSIRIS_RECEIPT_CLAIM_VERIFIER_REQUIRED=1` fails closed when
  unconfigured or material is missing; neither set = legacy
  Python-only, reported honestly as `python_only`.
- `claim_receipt_paper_order(..., material=...)`: material must match
  the claim args and pass Rust before the SQLite claim is touched;
  rejection takes no claim row. Both call sites in
  `paper_receipt_execution.py` pass full material.
- `tests/test_receipt_claim_rust.py`: status honesty, digest binding,
  agreeing/rejecting verdicts, digest-mismatch/malformed/missing
  material fail-closed, no-row-on-reject, replay + conflict.

Honest limits: the claim digest is unkeyed (catches tampered/mismatched
material, not a compromised Python that recomputes it — that is ranks
1–3); SQLite remains the atomic replay arbiter; unconfigured mode is
still Python-only until the operator pins the binary and sets
required mode. A Rust verdict is claim eligibility, never order
approval and never live authorization.

## 6. Migration mechanics (every rank)

1. **Interim pattern** (proven twice): digest-pinned Rust verifier
   binary + Python bridge + required-mode fail-closed + honest
   `python_only` status when unconfigured. **Target pattern**:
   AF_UNIX daemon with `SO_PEERCRED` (reuse `verified_receipt_unix.py`
   shape), length-framed, schema-versioned; Python proposes, Rust
   decides, signed single-use tokens where approval is issued.
2. Shared conformance/golden vectors extended, never weakened; the
   Python advisory check and Rust authority must agree or reject.
3. No Python fallback for a Rust decision, ever. Unconfigured is
   reported, not silently claimed as Rust-verified.
4. CI grep gate (Phase 0 of the trust-boundary doc): no new
   `Ed25519PrivateKey`/`hmac.new`/secret-env reads/`check_execution`
   call sites in `api/` without a §3/rank entry.
5. Each rank lands paper-only with `live_trading_authorized=false`
   asserted in verdicts/responses, and external gates (second host,
   independent reviewer, vendor licence) are never fabricated as
   migration evidence.
