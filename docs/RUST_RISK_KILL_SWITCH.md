# Rust risk/kill-switch migration audit (paper-only)

Architecture: Rust is the trust boundary (P2P, cryptography, risk
kernel, untrusted-input parsing; Python proposes, Rust verifies).
`live_trading_authorized=false` everywhere; nothing here authorizes a
live order.

## Already in Rust (mirrored, conformance-vectored)

- `check_order`, `pretrade_gate`, `check_execution` in
  `crates/risk-kernel/src/lib.rs` mirror `osiris_api/risk.py`
  (order/position/daily-loss caps, gross exposure, kill-switch /
  stale-feed / clock / timestamp gates, exact reason strings) against
  `tests/risk_conformance.csv` and
  `tests/risk_execution_conformance.csv`.

## Ranked Python-only risk decisions

1. **Operator env kill-switch evaluation + effective composition**
   (migrated in this change). `OSIRIS_PAPER_KILL_SWITCH` is consulted
   on every approval/fill path (`authorize_paper_submission`,
   `_submit_new_order`, fill-time `_fill_risk_reason`,
   `paper_workflow`, `paper_execution_gate`, durable ledger,
   integration gate), yet both readings and the
   persisted-or-operator-or-caller composition were decided solely by
   Python string parsing of untrusted operator input. Now mirrored in
   `crates/risk-kernel/src/kill_switch.rs` with shared vectors
   (`tests/kill_switch_conformance.csv`), a `kill-switch-eval` binary,
   and a digest-pinned fail-closed bridge
   (`osiris_api.rust_kill_switch`, same pattern as
   `rust_trust_boundary`): disagreement, a broken configured binary,
   or `OSIRIS_RUST_KILL_SWITCH_REQUIRED=1` with no binary all read as
   engaged. Unconfigured keeps legacy Python-only behaviour and says
   so in `rust_kill_switch_status()`.
2. **Exact decimal veto + mark freshness + fill-time cash/position
   + reference-price deviation** (migrated): `exact_risk.rs` decides
   all four with exact scaled-integer arithmetic over a small
   sign-magnitude bignum (no floats, no new dependency), pinned to
   the Python mirror in `osiris_api.rust_exact_risk` by
   `tests/exact_risk_conformance.csv`. The digest-pinned
   `risk-veto-eval` bridge is wired into `_decide_pretrade`, so
   authorize, submit and fill all pass through it; disagreement, a
   broken binary, or `OSIRIS_RUST_EXACT_RISK_REQUIRED=1` with no
   binary vetoes. Unconfigured keeps legacy Python-only behaviour
   and says so in `rust_exact_risk_status()` -- deployment must pin
   the binary and set REQUIRED=1 for the Rust authority to be
   mandatory. The adverse-unrealized daily-loss re-check
   (`_adverse_daily_pnl`) and instrument-master catalog assessment
   stay Python: stateful book aggregation and catalog data, not a
   pure decision.
3. **Paper-broker credential gateway** (migrated):
   `broker_gateway.rs` + `paper-broker-gateway` binary hold the
   Alpaca PAPER credential in an operator-owned 0600 file that only
   Rust reads; Python receives at most a truncated fingerprint and
   cannot solely approve -- an operator-issued, single-use,
   order-fingerprint-bound approval token (MAC keyed by the
   credential secret, consumed against a durable fsynced ledger) is
   required per submission, and Rust itself POSTs to the hardcoded
   paper origin. `OSIRIS_PAPER_BROKER_GATEWAY_REQUIRED=1` refuses
   the legacy credentials-in-Python broker constructor. No live
   origin exists to configure.

## Stays Python, and why

- Ledger persistence, audit append, exposure aggregation from the
  book (`_book`, `_open_buy_exposure`, `_submission_exposures`):
  stateful I/O and accounting, not a pure decision; Rust verifies
  decisions over inputs Python reads from the ledger.
- Instrument catalog, workflow approval aggregation, admin/dashboard
  views: data and presentation, outside the risk trust boundary.
- `risk_validation.RiskEngine`: always denies by design until a real
  portfolio gate exists; nothing to migrate yet.
