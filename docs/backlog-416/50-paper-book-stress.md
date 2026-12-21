# Package 50: stress the canonical paper book

`POST /research/portfolio/stress` shocks weights the caller supplies. It does
not read the paper book. `POST /paper/execution/stress` reads reconciled
positions and marks. The body may contain only `as_of`, `shocks`, and the
optional `loss_limit`. A replacement `positions` list is rejected.

A shock is a decimal string strictly above -1 and at most 5. `BTC: "-0.10"`
moves that holding's mark by minus 10 percent. `"*"` shocks every holding and
cannot be combined with a named symbol. A shock for a symbol that is not held
is rejected. A held symbol with no shock is rejected. Duplicate symbols after
case/whitespace normalisation (`btc` plus `BTC`) are rejected instead of
silently keeping the last shock. A missing or stale mark returns `incomplete`
and no total.

With `loss_limit` (a non-negative decimal string) the report carries
`breach`/`breach_evaluable`: breach is true when the stressed P&L change is
below `-loss_limit`. When the book cannot be stressed, `breach` is `null`
(unknown), never `false`. Every report carries an `input_digest` (SHA-256 of
the canonical inputs) so a reviewer can re-run the exact computation.

The call does not write the book. `book_mutated` is false. `live_execution`
and `live_trading_authorized` are false. A corrupt audit returns
`unavailable`. This is a mark shock of the current paper inventory, not a
macro scenario, a liquidity haircut, or a historical crisis replay.

Named reproducible scenarios (crash, gap, volatility shock, liquidity
freeze with an exit-cost haircut) live in
`prod_services/stress_service.py:run_scenario_library` (#388). Their
magnitudes are provisional and explicitly unapproved
(`scenario_library_approved: false`); independent risk sign-off on the
scenario library and loss limits remains the external closure gate.
