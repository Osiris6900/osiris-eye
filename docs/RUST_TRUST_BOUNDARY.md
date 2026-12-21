# Rust Trust Boundary — Python Proposes, Rust Verifies/Approves

Status: architecture rule + audit inventory. Base: `33f07a2` (main).
Owner direction: **core Rust, dimag (brain/research) Python**.
Scope invariant, unchanged by this document: **PAPER-ONLY,
`live_trading_authorized=false`, fail-closed.** Nothing here authorizes
live trading, a live broker hostname, or weakening any existing gate.
This is an audit and migration plan; it changes no runtime behaviour.

Path shorthand below: `api/` = `services/quant-api/src/osiris_api/`.
Line numbers are at base `33f07a2`.

## 1. The rule

> **Python proposes. Rust verifies and approves.**
> Python never holds private keys, shared signing secrets, broker
> credentials, or TOTP seeds, and Python never sole-approves an order,
> a kill-switch release, a model promotion, or an evidence bundle.

Concretely:

1. **Python is the brain**: research, signals, feature/model work,
   backtests, API contracts, dashboards, explanations, and *proposals*
   (paper intents with full provenance). Python may run preliminary,
   advisory checks for UX — their result is never authority.
2. **Rust is the core**: the only component that (a) holds private /
   symmetric secret material, (b) verifies signatures/HMACs as the
   authoritative check, (c) evaluates risk limits + kill-switch +
   freshness as the authoritative decision, (d) latches/releases the
   kill switch, (e) signs approvals/evidence, and (f) talks to any
   broker/vendor with credentials.
3. **Approval is a Rust-signed, single-use token**, bound to the exact
   intent hash (instrument, side, quantity, price, account, limits
   snapshot, kill-switch epoch, expiry, nonce). A boolean, a dict, or
   a Python function return is not an approval.
4. **Rust does not trust Python-supplied state.** Position, gross
   exposure, daily PnL, limits, kill-switch state, mark freshness, and
   clock health must come from Rust-owned storage or independently
   verified feeds — never from fields in the proposal. (Today's
   `authorize_paper_submission` already follows this principle inside
   Python; the migration moves the *owner*, not the principle.)
5. **Fail closed across the boundary**: Rust unreachable, IPC
   unauthenticated, token expired/replayed/mismatched, key material
   missing, or clock degraded ⇒ reject. No Python fallback approval,
   ever. There is no "temporary" Python-only path.
6. **Engaging safety is easy, releasing it is hard.** Any authenticated
   operator (and any automatic incident path) may *engage* the kill
   switch. Only Rust, after risk-officer authentication (MFA) and
   incident clearance, may *release* it.
7. Public keys are not secrets: Python may hold public keys and verify
   signatures as defence-in-depth, but the authoritative verification
   that gates an action happens in Rust.

Why: Python is the largest, fastest-changing, most dependency-heavy
surface (670 `.py` files / ~119k LOC vs 56 non-vendor `.rs` files /
~14k LOC at base; `api/` alone is ~51k LOC). A compromise or bug in
the research/API process must not yield key material or an approved
order. Today it yields both, because the same process holds the
secrets and makes the decision (see §3). The existing code is
unusually fail-closed for a Python system — this plan preserves those
semantics and moves their *custody*.

## 2. Current state in one paragraph

A Rust risk kernel exists (`crates/risk-kernel/src/lib.rs:29`
`check_order`, `:104` `check_execution`, with kill-switch/freshness
controls) and a Rust p2p-node holds real Ed25519/X25519 identity and
E2EE (`services/p2p-node/src/e2ee.rs`, `revocation.rs`,
`paper_signal.rs:126` HMAC signer/verifier). **But the Rust kernel is
not in the runtime approval path**: it is kept honest only by shared
conformance vectors (`crates/risk-kernel/src/lib.rs` tests). The
runtime authority is Python — stated explicitly at
`api/paper_execution.py:1732`: "`check_execution` is the Python
authority that matches the Rust kernel's shared vectors." There is no
FFI/subprocess/IPC call from quant-api to the risk kernel. The one
existing Rust→Python trust channel, the verified-receipt Unix socket
with `SO_PEERCRED` (`api/verified_receipt_unix.py:68`,
`api/verified_receipt_consumer.py:57`), is the pattern to reuse — in
the opposite direction (Python proposes over AF_UNIX, Rust decides).

Positive baseline to preserve: no live path was found.
`_refuse_live` (`api/paper_execution.py:202`) rejects on
`OSIRIS_ENABLE_LIVE_EXECUTION` being set at all; dangerous admin
actions (`place_live_order`, `export_private_key`,
`disable_risk_gate`, `erase_audit`) are denied for every role
(`api/admin_centre.py:58`); model promotion
(`api/control_plane/models.py:169`) and release deploy
(`api/control_plane/deployment.py:110`) already verify with
public keys only. Severity below is therefore rated by *trust-boundary
impact if this code were ever pointed at real money*, discounted by
the current paper-only blast radius — not by present exploitability
against live funds (there are none).

## 3. Inventory — where Python holds/verifies/approves today

Severity: **C**ritical = secret + approval in one Python process, or
forgeable authority. **H**igh = sole approval / kill-switch control /
private key in Python. **M**edium = credential or auth verification
in Python with good fail-closed mitigations. **L**ow = public-key
verify, presence-only, or library-only duplicate of a Rust function.
Priority: P0 = migrate first (blocks any future live discussion),
P1 = next, P2 = later / delete-duplicate, Keep = may stay in Python
under §1.7 with Rust as authority.

### 3.1 Risk approval (Python sole-approves)

| ID | Location | What Python does | Sev | Pri |
|---|---|---|---|---|
| R1 | `api/risk.py:44` `check_order`, `:95` `pretrade_gate`, `:120` `check_execution` | The authoritative risk decision (notional/position/daily-loss/gross, kill, freshness, risk-service). Mirrors Rust kernel but Rust is never called. | C | P0 |
| R2 | `api/paper_execution.py:1725` `_decide_pretrade`, `:1782` `authorize_paper_submission` | Ledger-bound pre-trade approval for broker submission; reads limits/kill/PnL from Python-owned SQLite, approves in-process. | C | P0 |
| R3 | `api/paper_execution.py:2016` `submit_paper_order`, `:4468` `api_submit` | Paper order submission; HTTP caller asserts `risk_service_available` (defaults true if omitted, `:4482`) and `kill_switch_active` (defaults false, `:4483`) — mitigated by persisted-kill OR at `:1887`, but flags are caller-shaped. | H | P0 |
| R4 | `api/paper_execution_gate.py:38` `authorize_paper_order`; `api/ghost_trade_router.py:41` | Second, parallel paper authorization path (caller-supplied context booleans: model/feed/kill). | H | P0 |
| R5 | `api/paper_integration.py:163` `evaluate_paper_signal` → `check_order` `:182`; `api/main.py:506` `/risk/check`; `api/p2p_ingestion.py:291`; `api/paper_workflow.py:66` | Four more call sites where a Python `check_order`/`check_execution` result is the approval of record. | H | P0 |
| R6 | `api/paper_execution.py:4277` `submit_approved_workflow` | Forwards a plain dict claiming `PAPER_INTENT_APPROVED`. Honestly documented as not authentication and ledger rechecks — but the recheck is still Python (R2). | M | P1 |
| R7 | `api/risk_validation/engine.py:27`, `api/operator_health_gate.py:11`, `api/phase11_systems.py:143` `evaluate_kill_switch` | Additional advisory risk/kill evaluators; risk of a future caller treating advisory output as authority. | L | P2 |

### 3.2 HMAC / shared secrets (verifier can forge the signer)

Symmetric HMAC means the Python verifier holds the same secret as the
signer: anyone with the quant-api environment can mint valid
"trusted" observations/attestations. This is the single largest
structural weakness, independent of language — the fix is asymmetric
signatures with the private half in Rust (or the signer), Python/Rust
verifying with public keys.

| ID | Location | What Python does | Sev | Pri |
|---|---|---|---|---|
| S1 | `api/paper_integration.py:114` `sign_paper_signal`, `:123` `verify_paper_signal`, secret from `OSIRIS_OBSERVATION_HMAC_KEY` `:165` | Holds observation HMAC secret; also ships the signer in the verifier's process. Replay cache is per-process (`:134` note: multi-worker = one replay per worker). | C | P0 |
| S2 | `api/integration_gate.py:137` `attestation_signature`, `:165` `_check_attestation`, secret `OSIRIS_INTEGRATION_GATE_SECRET` `:204` | One shared secret attests **all four roles** (observation/license/model_approval/risk_approval); `actor` is an unauthenticated string, so the separation-of-duties check (`:262`, model actor ≠ risk actor) is forgeable by any secret holder naming two actors. | C | P0 |
| S3 | `api/control_plane/identity.py:24` `totp`, `:192` `verify`, `:161` `enroll` | Generates, seals, **decrypts and checks** TOTP seeds in Python; seed returned over HTTP at enroll (`api/control_plane/api.py:363`). Same process that decrypts seeds also mints sessions (`identity.py:243` `login`, `:280` `session`). | H | P1 |
| S4 | `api/main.py:80` `require_api_token` (secret `:93`), `api/ultra_fast_routes.py:35` | Single shared `OSIRIS_API_TOKEN` bearer for the whole API incl. paper orders/kill-switch; **unset + non-production = open API** (`main.py:96`). No per-actor identity. | H | P0 |
| S5 | `api/admin_centre.py:82` `AdminAuth`, `:130` `resolve`, tokens `OSIRIS_ADMIN_TOKENS` `:78` | Per-role bearer tokens held in plaintext env JSON, minimum length **8** (`:79`), compared in Python. RBAC itself (`:63` `authorize`) is sound and fail-closed. | H | P1 |
| S6 | `api/control_plane/secrets.py:514` `active_secret`, `:533` `recognize_secret` | Returns/compares opaque secret material from the key ring to Python callers. | M | P1 |
| S7 | `api/paper_authority.py:53` `OSIRIS_PAPER_WRITER_TOKEN` | Single-writer fence token; unset ⇒ shared `shared-file` owner (`:5` doc) — fence is opt-in, and token is a plain string identity, not a key. | M | P1 |

### 3.3 Private keys / key custody in Python

| ID | Location | What Python does | Sev | Pri |
|---|---|---|---|---|
| K1 | `api/control_plane/secrets.py:244` `KeyRing`, `:395` `load_configured_key_ring` (`OSIRIS_KEY_RING` env inline `:404`, `OSIRIS_KEY_RING_FILE` `:403`, legacy `OSIRIS_CONTROL_MASTER_KEY` `:377`) | Whole key ring — AES-256-GCM identity-master, Ed25519 audit-signing, opaque secrets — parsed into Python memory; inline-env source puts all material in the process environment. File source has good checks (no symlink/world-readable, `:328`). | C | P0 |
| K2 | `api/control_plane/secrets.py:663` `EncryptedSecrets` (AESGCM `:688`), `:715` `get`/`open` | Decrypts stored secrets (incl. TOTP seeds) to plaintext in Python. `ExternalKmsAdapter` (`:651`) is a disabled stub — no KMS/HSM path exists. | H | P0 |
| K3 | `api/control_plane/secrets.py:550` `sign_evidence` (Ed25519 private `:556`), `:566` `verify_evidence_signature` (rebuilds private key `:584` just to verify) | Evidence signing key in Python; verifier needlessly reconstructs the private key instead of using a public key. | H | P1 |
| K4 | `api/audit_evidence.py:86` `load_signing_key` (`OSIRIS_AUDIT_SIGNING_KEY_FILE` `:88`), sign at `:233`, `:533` via `api/control_plane/custody.py:17` `sign_bundle` | Audit checkpoint/bundle Ed25519 private key read by the API process; whoever compromises quant-api can sign a clean audit history. Unset-by-default is the mitigation. | H | P1 |
| K5 | `api/p2p_identity.py:26` `generate_node_identity` (returns `private_key` string `:32`), `:37` `sign_enrollment_challenge` | Generates/uses node Ed25519 private keys in Python. Library-only (not HTTP-exposed; registry verify at `:88` is public-key) and duplicates Rust p2p-node identity. | M | P2 |
| K6 | `api/p2p_e2ee.py:86` `generate_transport_identity` (returns private `:92`), `:102` `encrypt_for_peer` (takes signing private key as string `:106`), `:251` `decrypt_from_peer` (transport private `:255`) | Full E2EE private-key handling in Python, duplicating `services/p2p-node/src/e2ee.rs`. Library-only today. | M | P2 |
| K7 | `api/control_plane/replication.py:28` `Replicator.sign` (Ed25519 private), verify `:66` public | Signing half in Python; verify half is correctly public-key-only (keys from `OSIRIS_REPLICATION_PUBLIC_KEYS`, `api/control_plane/api.py:600`). | M | P2 |
| K8 | `api/control_plane/custody.py:26` `verify_bundle`, `api/control_plane/models.py:169` `promote`, `api/control_plane/deployment.py:110` `deploy`, `api/audit_evidence.py:151` `verify_evidence` | **Good pattern**: public-key-only verification. Keep as defence-in-depth; Rust becomes authority for promotion/deploy decisions. | L | Keep |
| K9 | `api/research_lab/secrets.py:34` `audit`, `api/provider_bootstrap.py:25`, `api/provider_connectors.py:3` | **Good pattern**: presence/reference-only, never returns values. | L | Keep |

### 3.4 Kill switch (multiple switches, asymmetric auth)

There is no single kill switch: there are at least five mechanisms,
with different owners and different release rules. Unifying them
under one Rust latch is a P0 safety item.

| ID | Location | Mechanism | Sev | Pri |
|---|---|---|---|---|
| T1 | `api/paper_execution.py:1637` `set_kill_switch`, HTTP `POST /paper/execution/kill-switch` `:4561` | Persisted paper kill. **Release (`active=false`) needs only the shared API token (S4) — no RBAC role, no MFA** — while engaging ingestion kill requires `risk_officer` (T2). The most dangerous direction has the weakest auth. | C | P0 |
| T2 | `api/admin_routes.py:261` `POST /network/kill-switch` → `api/admin_centre.py:384` `set_ingestion_enabled` (mutates `os.environ` `:392`) | Ingestion kill; `activate_kill_switch` permission (`admin_centre.py:52`, risk_officer only) but state is a process env var — lost on restart, invisible to other workers. | H | P0 |
| T3 | `api/integration_gate.py:267` `OSIRIS_PAPER_KILL_SWITCH` env + caller flag | Third switch: env-var, engaged unless explicitly disengaged (good default), caller may only engage. | M | P1 |
| T4 | `api/control_plane/incidents.py:214` `engage_paper_kill_switch`, route `api/control_plane/api.py:889` (`operations` scope) | Incident latch → calls T1 engage-only. Correct direction; still Python-to-Python. | M | P1 |
| T5 | `api/paper_execution.py:1606` account init `kill_switch=0`; `api/risk.py:95` defaults; `api/paper_workflow.py:26` default `True` | Defaults are mostly fail-closed, but a fresh paper account starts **disengaged** and each gate re-derives kill state from a different source. | M | P1 |

### 3.5 Broker / vendor credentials in Python

| ID | Location | What Python does | Sev | Pri |
|---|---|---|---|---|
| B1 | `api/control_plane/broker.py:121` `AlpacaPaperBroker` (key+secret headers `:129`), `:138` `submit`, `:237` `cancel` | Python holds Alpaca **paper** credentials and submits/cancels. Approval (R2) and credential use are the same process, and approval is not bound to submission: `authorize_paper_submission` returns, locks release, then POST happens (`:162`→`:204`) — kill-switch/limits can change in between (TOCTOU), and no single-use token is consumed. Fixed paper origin + disabled-by-default are mitigations. | C | P0 |
| B2 | `api/control_plane/connections.py:84` `test_broker`, creds from env `:100` | Constructs broker with env credentials for a GET probe. Read-only, but proves credential material flows through the API process. | M | P1 |
| B3 | `api/market_routes.py:86` vendor bindings, creds read `:93`; `api/control_plane/vendors.py:76` `VendorBarAdapter` (headers `:127` Alpaca secret, `:138`/`:145` bearer, `:151` apikey) | Market-data vendor secrets (Alpaca/OANDA/Polygon/TwelveData) held and sent by Python. Read-only data, but Alpaca data secret may be same-account as trading secret. | M | P1 |
| B4 | `api/control_plane/cli.py:102` worker session ref, `:156` kube token via `resolve_reference` (`secrets.py:813`), `:148` evidence/KMS ids | CLI resolves real tokens (worker session, Kubernetes) into Python. Operator-run, not API-exposed. | M | P2 |
| B5 | `api/control_plane/secrets.py:774` `VaultSecrets` (token `:775`, header send in `get` `:797`) | Vault client token held in Python; correct HTTPS-only validation. Target: Rust (or sidecar) is the Vault client, Python gets references/results only. | M | P2 |

Out of scope / not findings: `scripts/` checkers and evidence tools
that scan for secrets (`scripts/scan_committed_secrets.py`), verify
with public keys (`scripts/verify_audit_evidence.py`), or generate
throwaway fixture keys (`scripts/browser_platform20_fixture.py:19`);
hash-chaining/digest code (SHA-256 of non-secret data) throughout;
test fixtures. They hold no production authority. The rule for
scripts going forward: a script may *request* a Rust signature; it
may not load a production private key.

## 4. Top findings (read these first)

1. **Verifier = signer (S1, S2).** Shared-secret HMAC for paper
   signals and for all four integration-gate attestation roles means
   quant-api can forge the very evidence it checks, including both
   sides of the separation-of-duties rule. No amount of Python
   hardening fixes symmetric trust; move to Ed25519 with private keys
   outside Python.
2. **Approval + credentials + kill-release in one process
   (R1/R2 + B1 + T1).** The process that approves the order also
   holds the broker secret and can release the kill switch with a
   shared token. That is exactly the combination the boundary must
   break, even while paper-only.
3. **Rust kernel is a mirror, not a gate (R1).** Conformance vectors
   prove Python and Rust agree; they do not make Rust authoritative.
   Drift or a Python-only caller bypasses Rust entirely.
4. **Kill-switch fragmentation (T1–T5).** Five mechanisms, env-var
   state, restart amnesia, and weakest auth on release.
5. **Key ring in the API environment (K1/K2).** Inline
   `OSIRIS_KEY_RING` / legacy master key in env, decrypted TOTP seeds
   and evidence signing in-process, KMS adapter disabled. Custody
   must move before any feature that depends on these keys matters.
6. **Auth floor is low where it matters most (S4, S5).** Open API in
   non-production without a token; 8-char minimum admin tokens;
   single shared token for order/kill endpoints. MFA/RBAC exist but
   only guard the control-plane/admin surfaces, not paper execution.

## 5. Target state

```
            ┌────────────────────────── Python (dimag) ─────────────────────────┐
            │ research · signals · models · backtests · API · dashboard ·       │
            │ proposals (intent + provenance, NO secrets, NO approval)          │
            └───────────────────────────────┬───────────────────────────────────┘
                                            │ AF_UNIX, SO_PEERCRED-pinned,
                                            │ length-framed, schema-versioned
            ┌───────────────────────────────▼───────────────────────────────────┐
            │ Rust trust core (single authority)                                │
            │  risk-kernel decision · kill latch (durable, epoch) ·             │
            │  key custody (Ed25519/AES, KMS/HSM-backed) · TOTP/session verify  │
            │  attestation verify (public keys) · approval-token signer ·       │
            │  broker/vendor gateway (credentials never leave) · audit signer   │
            └───────────────────────────────┬───────────────────────────────────┘
                                            │ paper broker / vendors
```

- **Proposal**: `{schema, intent_id, instrument, side, quantity,
  limit_price, strategy/model provenance, observation evidence refs,
  requested_at}`. No position/PnL/limits/kill/freshness assertions —
  Rust reads those itself.
- **Decision**: Rust returns either a rejection reason or an
  **approval token**: Ed25519 signature over
  `hash(intent) | account | limits_snapshot_hash | kill_epoch |
  issued_at | expires_at (≤30s) | nonce`. The broker gateway (Rust)
  verifies and **consumes** the nonce atomically with submission,
  closing the B1 TOCTOU. Python may carry the token; it cannot mint,
  alter, or replay it.
- **Kill latch**: one durable Rust-owned latch with monotonic epoch.
  Engage: any authenticated operator / incident automation, no MFA.
  Release: risk_officer + MFA + no open kill-latched incident,
  recorded in audit. Every approval binds the epoch it was issued
  under; engaging the latch invalidates outstanding tokens.
- **Keys**: private/symmetric material only in Rust process memory
  (file 0600, no symlink — reuse `secrets.py:328` checks — or
  KMS/HSM unwrap inside Rust). Python environment contains **no**
  `OSIRIS_KEY_RING`, master key, HMAC secret, broker/vendor secret,
  admin token, or TOTP seed. Python holds public keys + references.
- **Attestations**: per-actor Ed25519 keys; observation/license/
  model/risk actors sign with distinct keys registered in Rust.
  Separation of duties becomes cryptographic, not a string compare.
- **Auth**: Rust verifies admin/session/TOTP (or issues short-lived
  signed session tokens Python merely forwards). Minimum token
  entropy and fail-closed-when-unconfigured apply in **every**
  environment, not only production.
- **Audit**: Rust signs checkpoints; Python verifies with the public
  key and displays. A compromised Python cannot rewrite history.
- Invariants in every response remain: `mode=paper_only`,
  `live_trading_authorized=false`, `broker_order_submitted` truthful.
  The Rust core has no live hostname and refuses live configuration
  the way `_refuse_live` does today.

## 6. Migration order

Each phase is independently shippable, paper-only, and must keep CI
green with conformance vectors extended, not weakened. No phase may
introduce a Python fallback for a Rust decision.

- **Phase 0 — Freeze the boundary (docs/CI only).** Adopt this rule;
  CI grep gate: no new `Ed25519PrivateKey`, `hmac.new`,
  `from_private_bytes`, broker/vendor secret env reads, or
  `check_execution` call sites in `api/` without an entry in §3.
  Raise admin-token minimum and require `OSIRIS_API_TOKEN` whenever
  the API binds non-loopback (S4/S5 quick wins, still Python).
- **Phase 1 — Rust risk authority (R1–R5, T1–T5).** Extend
  `crates/risk-kernel` into a small daemon (or p2p-node module)
  owning limits, ledger-derived exposures, freshness, and the single
  kill latch; Python proposes over AF_UNIX (`SO_PEERCRED` pattern
  from `verified_receipt_unix.py:68`). Python `risk.py` becomes
  advisory-only; approval token per §5. Kill release requires
  risk_officer+MFA via Rust. *Accept*: killing Rust ⇒ all paper
  submissions reject; replayed/expired token rejects; conformance
  vectors pass against the daemon.
- **Phase 2 — Asymmetric attestations (S1, S2).** Replace both HMAC
  schemes with per-actor Ed25519; Rust verifies, holds the actor
  registry and replay cache (durable, not per-process). Keep
  canonical-message contracts and golden vectors, new schema version,
  no legacy HMAC fallback. *Accept*: quant-api env contains no
  signing secret; forged-actor and same-actor SoD attempts reject.
- **Phase 3 — Key custody (K1–K4, S3, S6).** Move key ring,
  `EncryptedSecrets`, evidence/audit signing, and TOTP verify into
  Rust; implement the KMS adapter there or keep 0600-file custody in
  Rust only. Python calls `sign/verify/seal/open` operations, never
  receives material (TOTP seed shown once at enroll by Rust-issued
  response). Fix K3 verify-with-private-key regardless of phase.
  *Accept*: no private/symmetric material in Python env/memory;
  `OSIRIS_KEY_RING` inline source deleted.
- **Phase 4 — Credential gateway (B1–B3, B5).** Broker submit/cancel
  and vendor fetches move behind Rust; Python sends approved intent
  + token, Rust consumes token and submits to the fixed paper
  origin. Vendor data returns as data, credentials never return.
  *Accept*: Alpaca/vendor secrets absent from Python; token
  consumption atomic with submission (TOCTOU test).
- **Phase 5 — Delete Python duplicates (K5–K7, R7, B4).** Remove or
  quarantine library-only Python identity/E2EE/replication signing
  in favour of Rust p2p-node; advisory evaluators renamed/labelled
  non-authoritative. *Accept*: §3 inventory re-audit shows only
  Keep rows remaining in Python.

Explicitly **not** in this migration: live trading, live broker
credentials/hostnames, weakening paper-only defaults, or moving
research/model code to Rust. Python remains the brain; only trust
moves.

## 7. Residual risk / open questions

- Same-host Rust daemon still shares a kernel/host with Python;
  `SO_PEERCRED` stops other local users/processes, not a root/host
  compromise. HSM/KMS and separate-host custody are later hardening.
- Rust ledger ownership (Phase 1) must decide SQLite sharing vs
  Rust-owned store; two writers to one file would re-create the
  split-brain problem `paper_authority.py` fences today.
- Clock/freshness authority should move with risk (Rust reads its
  own clock); Python-supplied timestamps stay untrusted input.
- This audit covered `api/`, `crates/`, `services/p2p-node/`
  interfaces, `scripts/`, `deploy/` by grep + targeted reading at
  `33f07a2`. It did not audit the web app's token handling, CI
  secrets, or deployment manifests; those need the same rule applied
  (browser holds no secrets; CI signs via OIDC/KMS, not stored keys).
