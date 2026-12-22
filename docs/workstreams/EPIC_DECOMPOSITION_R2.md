# Epic decomposition — round 2 (#412–#415, masters #405/#409)

Base: `main` 83763fc. Branch: `r2/epic-slices` (local only).
Invariants held throughout: paper-only, `live_trading_authorized=false`,
ghost/keyless, licensed sources only, fail-closed, no fabricated evidence,
no live trading / billing / marketplace payments / cloud spend.

Status key: **done-in-repo** = code+tests already on main before this
round; **implemented-now** = added on this branch; **external-blocker** =
cannot be completed by code alone, exact human action named. Most packages
are mixed: a deterministic primitive in-repo plus an external acceptance
gate. A primitive is *not* production certification and ticks no epic
checkbox by itself.

New slices are pure `research_lab` primitives (deterministic, synthetic
inputs, fail-closed) and are deliberately **not** wired into the HTTP
router: exposing them is a separate review decision.

## Implemented now (this branch)

| Slice | Epic | Module | Tests |
|---|---|---|---|
| Formal invariant trace checker + bounded model checker (counterexamples) | #415 formal verification | `research_lab/invariants.py` | `test_epic_invariants_415.py` (7) |
| Black-Scholes price/Greeks, put-call parity, implied vol w/ no-arb bounds | #414 derivatives | `research_lab/derivatives.py` | `test_epic_derivatives_414.py` (6) |
| Authorized, poisoning-resistant federated aggregation + screen | #415 federated learning | `research_lab/federated.py` | `test_epic_federated_415.py` (5) |
| Adversarial synthetic simulator + fail-closed admission gate | #415 adversarial simulation | `research_lab/adversarial.py` | `test_epic_adversarial_415.py` (4) |
| Backtest integrity audit: survivorship/PIT universe, lookahead, costs, reproducibility fingerprint | #413 backtesting | `research_lab/backtest_integrity.py` | `test_epic_backtest_integrity_413.py` (5) |
| Multi-tenant isolation, scoped keys, quotas, audit log | #414 multi-tenancy | `research_lab/tenancy.py` | `test_epic_tenancy_414.py` (4) |
| Causal spec validation (bad-control rejection) + placebo falsification | #415 causal inference | `research_lab/causal.py` | `test_epic_causal_415.py` (5) |
| Hash-linked source→transform→model→risk→paper-fill lineage chain | #415 data lineage | `research_lab/lineage.py` (extended) | `test_epic_lineage_415.py` (3) |
| Health rollup (unknown ≠ healthy) + SLO burn rate | #413 observability | `research_lab/health.py` | `test_epic_health_413.py` (3) |

## #412 — six parallel tracks

| Package | In-repo status | Remaining blocker (exact human action) |
|---|---|---|
| AI trading engine | done-in-repo: `research_lab/signals.py`, `signal_conflict_resolver.py`, `model_oos_harness.py`, `walk_forward.py` (leakage-adjusted OOS) | Independent model/risk approval (#369): a named independent reviewer must sign the OOS evidence pack. |
| Independent risk | done-in-repo: `risk.py`, `paper_order_guard.py`, `research_lab/risk.py`, `capital.py`; implemented-now: invariant checker proves kill-switch/exposure guards over all bounded action sequences | Independent risk signoff (human), as above. |
| Paper execution E2E | done-in-repo: `paper_pipeline.py`, `durable_paper_ledger.py`, `paper_receipt_execution.py`, acceptance tests | Independent acceptance run + signoff (#367/#371); no code substitute. |
| Licensed multi-asset feeds | done-in-repo: `authorized_feeds.py`, `feed_admission.py`, `market_feed_gate.py` (deny on missing rights) | **Vendor entitlement**: owner must execute licence(s) and supply credentials via the approved flow (#353 intake). |
| P2P network | done-in-repo: Rust node, `p2p_local_peer_metrics.py`, receipt bridge | **Second independent host**: owner must provision/run a peer on a separate host/network for NAT/relay/outage evidence (#366, #405). |
| Admin Control Centre | done-in-repo: `admin_centre.py`, draft-only UI #407, explicit-unknown states; implemented-now: health rollup primitive | Independent browser E2E acceptance + reviewer signoff (#409 track 1–2). |

## #413 — ten institutional workstreams

| Package | In-repo status | Remaining blocker |
|---|---|---|
| Historical backtesting | done-in-repo: `backtesting.py`, `walk_forward.py`, `phase5_backtesting.py`, backtest registry (#421); implemented-now: integrity audit (survivorship/lookahead/costs/fingerprint) | Licensed point-in-time historical dataset (vendor licence, owner action) for real-data evidence. |
| Model training pipeline | done-in-repo: `model_feature_lineage.py`, `research_lab/drift.py` (PSI), `registry.py`, `lifecycle.py`, leakage checks in `model_oos_harness.py` | Independent model validation signoff (human reviewer). |
| Smart order routing | done-in-repo: `ghost_trade_router.py` (ghost/keyless), `research_lab/tca.py`, `shadow.py` | Authenticated sandbox venue access requires broker/exchange credentials (owner-supplied); live routing stays unauthorized. |
| Portfolio optimization | done-in-repo: `portfolio_construction.py`, `research_lab/capital.py`, `paper_stress.py` | Independent risk approval of limits (human). |
| Market microstructure | done-in-repo: `market_mechanics_microstructure.py`, `research_lab/liquidity.py`, `paper_depth_execution.py` | Licensed order-book data for empirical calibration (vendor licence). |
| News/event intelligence | done-in-repo: `event_correlation.py`, `world_event_watch.py`, `point_in_time_provenance.py` | Licensed news source rights (vendor licence, owner action). |
| Distributed storage | done-in-repo: `durable_paper_ledger.py`, `observation_outbox.py`, `research_lab/reconcile.py` (replay guard) | Cross-peer consistency evidence needs the second independent host (#366). |
| Disaster recovery / HA | done-in-repo: recovery-artifact verification (#351), `research_lab/deploy.py` rollback gate | **Independent-host backup/restore drill** with measured RTO/RPO (#322): owner must provide second host + run drill. |
| Security / independent audit | done-in-repo: `research_lab/iam.py`, `secrets.py`, `compliance.py`, audit chain phases 15–18 | **External cryptography review** (#323): owner must commission an independent reviewer; signed acceptance required. |
| Production observability | done-in-repo: `control_plane/observability.py`, `peer_metric_alerts.py`, `delivery_metrics.py`; implemented-now: health rollup + SLO burn rate | Production deployment + alerting destination are owner decisions; no prod rollout authorized. |

## #414 — twelve platform tracks

| Package | In-repo status | Remaining blocker |
|---|---|---|
| Exchange/broker sandbox connectivity | done-in-repo: `ibkr_adapter.py`, `market_connectivity.py`, capability/gating code (keyless/ghost) | **Broker sandbox credentials** must be supplied by the account owner; none may be fabricated. |
| Derivatives | implemented-now: Black-Scholes/Greeks/parity/implied-vol; done-in-repo: `paper_collateral.py`, corporate-actions handling | Licensed derivatives market data + margin schedule from a venue/broker (external). |
| Cross-market arbitrage research | done-in-repo: `satellite_arb.py`, `advanced_intelligence.py` research primitives | Synchronized licensed multi-venue feeds (vendor licences); executable-liquidity claims need venue access. |
| Alternative data | done-in-repo: provenance/admission gates (`point_in_time_provenance.py`, `authorized_feeds.py`) | **Licensed source catalog entitlements**: owner executes vendor licences. |
| Market regime detection | done-in-repo: `control_plane/market_views.py` `regime_diagnostic` + `regime_oos`, `advanced_systems.regime_change` | Independent OOS validation signoff (human). |
| Execution simulator | done-in-repo: `shadow.py`, `paper_depth_execution.py`, `paper_execution.py` (partial fills); implemented-now: adversarial scenarios | Calibration against licensed venue data (external). |
| Treasury | done-in-repo: `paper_capital.py`, `paper_collateral.py`, `research_lab/capital.py`, reconciliation primitives | Real cash/collateral/settlement requires banking/broker relationships (owner + legal). Paper-only until then. |
| Multi-tenancy | implemented-now: isolation/scoped-key/quota/audit primitive | Wiring into persistence/API + tenant onboarding is a product/owner decision; no billing attached. |
| IAM | done-in-repo: `research_lab/iam.py` (RBAC, MFA-required roles, session gate), `secrets.py` | Real identity provider + MFA enrolment for named users (owner action). |
| Regulatory compliance | done-in-repo: `research_lab/compliance.py` (report-only rules), `paper_surveillance.py` | **Jurisdiction-specific legal review + KYC/AML provider**: owner must engage counsel/provider. Code must not make legal determinations. |
| Billing | not implemented (deliberately) | **Owner decision + payment provider account**; marketplace/subscription payments are explicitly out of scope without separate approval. |
| Deployment/release | done-in-repo: `research_lab/deploy.py` fail-closed release gate, CI, release-gate inventory | Signed-artifact keys + staging/prod environments: owner must provision; no cloud spend authorized. |

## #415 — ten advanced R&D packages

| Package | In-repo status | Remaining blocker |
|---|---|---|
| Distributed AI training | done-in-repo: `registry.py`; round-5: `research_lab/distributed_training.py` — synthetic-worker-only planning, hard worker/step/compute/cost/restart caps, deterministic checkpoint identity + chain verification, fault-recovery state machine (no checkpoint or no restart budget => failed) | Real worker fleet = cloud spend + credentials: owner approval and budget required. Not started. |
| Federated learning | implemented-now: authorized robust aggregation, norm bound, quorum, poisoning screen | Real participant enrolment/identity + privacy review (human/legal) before any real data. |
| Causal inference | implemented-now: spec validation, bad-control rejection, placebo falsification; done-in-repo: `hypothesis_ledger.py` | Point-in-time licensed dataset + independent review of any causal claim. |
| Adversarial market simulator | implemented-now: seeded crash/stale/spoof/outage/flash scenarios + gate | None for synthetic scope; empirical calibration needs licensed data. |
| Autonomous research agent | done-in-repo: `research_cycle.py`, `keyless_research.py`, registry; round-5: `research_lab/research_agent.py` — sandbox step/compute/wall budget + tool allow-list (execution/payment/shell tools forbidden), backtest-fingerprint binding, mandatory non-self human approval of exact fingerprint, paper-research scope only | Real compute budget (cloud spend) + owner approval policy for any deployment. Deployment stays human-gated. |
| Strategy marketplace | round-5: `research_lab/marketplace.py` — provenance (lineage head + backtest fingerprint) + disclosure validation, guaranteed-return language refused, author!=reviewer review workflow with mandatory checklist, deny-by-default paper-use entitlements; price/payment fields rejected, `live_use` always denied | **Owner/legal decision + payments**: payments/billing remain out of scope without separate approval; no payment can create an entitlement in this primitive. |
| Hardware acceleration | round-5: `research_lab/hardware_parity.py` — deterministic CPU EWMA reference, candidate parity within tolerance + bitwise determinism over >=2 runs; non-CPU device claims reported unverified and cannot pass (`gpu_verified=false`) | GPU hardware/cloud budget (owner spend approval) + benchmark environment for any GPU claim. |
| Zero-trust P2P security | done-in-repo: `p2p_identity.py`, `p2p_e2ee.py`, IAM/secrets primitives, revocation store | Multi-host mutual-auth/rotation/revocation evidence needs second independent host (#405/#366). |
| Data lineage | done-in-repo: `model_feature_lineage.py`, feature hash, hash-linked chain; round-5: `research_lab/paper_lineage.py` wired into `paper_pipeline._account_result` — every returned/persisted paper result carries a verified source→transformation→model→risk→paper_fill chain, incomplete/mismatched lineage fails closed, replay/blocked-receipt-then-fill reproduce the identical head | Independent acceptance run + signoff (#367/#371); lineage proves provenance, not profitability or live readiness. |
| Formal verification | implemented-now: trace invariant checker + bounded model checker with counterexamples | Unbounded proof (e.g. TLA+/Lean) + independent review if stronger assurance is wanted; bounded checking is the current evidence level. |

## Masters #405 / #409

No new code: both are acceptance/coordination masters. Their remaining
items reduce to the external blockers above — second independent host
(NAT/relay/HA/DR evidence), vendor licences/credentials, external crypto
review (#323), independent model/risk/release signoff (#369/#371), and
owner decisions on billing/marketplace/cloud spend. None can be closed by
unit tests, and none was ticked or claimed by this round.

## Round 5 (#415 follow-up slices, base 33f07a2)

Added `research_lab/distributed_training.py`, `research_agent.py`,
`marketplace.py`, `hardware_parity.py`, `paper_lineage.py` (+ wiring in
`paper_pipeline.py`) with `tests/test_epic_advanced_415_r5.py` (12 tests).
Invariants unchanged: paper-only, `live_trading_authorized=false`, no
billing/marketplace payments, no cloud/GPU spend, no fabricated evidence.
These primitives do not tick any #415 checkbox: real fleet, GPU,
marketplace payments, participant enrolment, licensed data and
independent signoffs remain external (see table above).
