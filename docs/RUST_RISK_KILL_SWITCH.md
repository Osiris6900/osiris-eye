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
2. **Exact decimal veto** (`_decimal_risk_reason`,
   `_adverse_daily_pnl` in `paper_execution.py`): exact
   Fraction/Decimal re-check of notional/position/gross/daily-loss
   (incl. adverse unrealized) after the float gate approves. Highest
   remaining value, but exact rational arithmetic in Rust needs a
   bignum decision (no new dependency taken here); the float kernel
   plus this veto stay until that is made.
3. **Mark-freshness window** (`_fresh`, `_symbol_mark_fresh`):
   age/skew bounds from persisted account config. Pure and small;
   next bounded candidate after the decimal veto decision.
4. **Fill-time cash/position sufficiency** (`_execution_reject`,
   reserved cash/qty checks): exact Decimal comparisons against the
   ledger; same bignum question as (2).
5. **Reference-price deviation** (`_reference_price_reason`) and
   **instrument-master assessment** (`instrument_decision`): policy
   plus catalog data; the catalog stays Python, the deviation bound
   could move with (3).

## Stays Python, and why

- Ledger persistence, audit append, exposure aggregation from the
  book (`_book`, `_open_buy_exposure`, `_submission_exposures`):
  stateful I/O and accounting, not a pure decision; Rust verifies
  decisions over inputs Python reads from the ledger.
- Instrument catalog, workflow approval aggregation, admin/dashboard
  views: data and presentation, outside the risk trust boundary.
- `risk_validation.RiskEngine`: always denies by design until a real
  portfolio gate exists; nothing to migrate yet.
