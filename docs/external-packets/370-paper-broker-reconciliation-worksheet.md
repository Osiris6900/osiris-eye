# Paper-broker reconciliation worksheet — #370

> **BLANK / NOT RUN.** No broker/sandbox account is claimed or contacted by
> this file. Existing material first: `docs/GHOST_KEYLESS_BROKER_OPTIONS.md`
> (ghost default; optional Alpaca **paper** profile, read-only connection
> test, credentials via secret manager only), `docs/IBKR_PAPER_MARKET_DATA.md`
> (read-only paper market data; adapter does not verify licensing),
> `docs/evidence/oms-reconciliation.schema.json` (required capture fields).
> This packet is the operator worksheet for an authorized paper/sandbox
> reconciliation. Live accounts and live order endpoints are out of scope
> permanently; `live_trading_authorized=false`.

## 0. Authorization record (fill before connecting anything)

- Broker/sandbox: __________  Environment: ☐ paper ☐ sandbox (never live)
- Account reference (last-4 or internal alias only — never full number): ______
- Owner authorization to use this account for reconciliation: ☐ given, date ______
- Credentials custody: secret manager reference only: __________ (no values here)
- Permitted operations: ☐ read account/positions/orders/fills
  ☐ submit paper orders ☐ cancel paper orders ☐ other: __________
- Market-data entitlement for this account confirmed separately (vendor
  packet): ☐ yes, reference __________ ☐ no — then prices are indicative only

## 1. Calibration assumptions under test (state before running)

- Assets/instruments: __________  Order types/sizes: __________
- Spread/depth/impact model + parameters: __________
- Fee schedule assumed vs broker paper schedule: __________
- Margin/borrow assumptions: __________  Partial-fill behaviour expected: ______

## 2. Reconciliation run (one row per scenario; retain raw sanitized exports)

| Scenario | Local paper state (orders/fills/cash/positions) | Broker paper state | Diff | Result |
| --- | --- | --- | --- | --- |
| Baseline sync (no orders) | | | | |
| Market order fill | | | | |
| Limit order partial fill → cancel | | | | |
| Rejected order (insufficient funds / invalid) | | | | |
| Duplicate submission / idempotent retry | | | | |
| Process restart mid-order, then replay | | | | |
| Disconnect/reconnect during fill | | | | |
| Negative-balance / margin-call path (paper) | | | | |
| End-of-day cash/position/P&L reconciliation | | | | |

Pass bar fixed in advance: reconciliation diff = __________ (schema expects
zero), external **live** order count = 0, no unexplained cash delta.

## 3. Capture (map to `docs/evidence/oms-reconciliation.schema.json`)

- Commit SHA (40 hex): __________  CI/run URL if any: __________
- Sandbox adapter identity/version: __________
- Idempotency replay result: ______  Restart replay result: ______
- Reconciliation diff: ______  External live order count: ______ (must be 0)
- Artifact hashes (`sha256sum` over sanitized exports): __________
- Deviations between assumed and observed fill/fee/margin behaviour: ______
- Operator signature/date: __________  Independent reviewer/date: __________

A read-only connection test (e.g. Alpaca paper `GET /v2/account`) proves
credentials work; it is not reconciliation and must not be recorded as such.
T14/T15 stay Partial until §2 passes against a real authorized paper
account and the capture is independently reviewed.
