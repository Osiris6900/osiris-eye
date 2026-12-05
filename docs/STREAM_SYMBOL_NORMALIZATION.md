# Stream symbol normalization

Vendor prints are not usable until `StreamSymbolNormalizer` resolves them.
The check is offline and process-local. It does not open a socket, and it
does not synthesize a price. A passing test is not release evidence for T07,
T08 or T09.

## What is admitted

`ingest` requires a provider symbol that `resolve_unique` maps to one
canonical instrument at the **event** time. A mapping that becomes effective
later is invisible. Two instruments at the same effective time are
`ambiguous_provider_symbol` (HTTP 409 on the resolve route).

The instrument must be tradable at that event time: active, on the tick grid,
inside its stored session. The existing stream gate then rejects a stale,
future, duplicate, out-of-order or gapped print and withholds the last price
on `read` once the print ages out.

## Entitlement

Each provider needs an operator policy with `redistribution_rights` equal to
`permitted`, a non-empty `entitlement_reference`, and the canonical
instrument id in `instruments`. Anything short of that is refused:

- no policy: `feed_provider_policy_missing`
- rights not exactly `permitted`: `feed_redistribution_not_permitted`
- blank reference: `feed_entitlement_reference_missing`
- instrument omitted: `feed_instrument_not_authorized`

The reference is a label, not a credential and not a contract. Admitted ticks
keep `vendor_rights_verified: false` and `t09_accepted: false`. T09 stays
Remaining until the source owner supplies the licence evidence in
`docs/release/T09_VENDOR_RIGHTS_CHECKLIST.md`.

## What this does not do

The price is `raw_unadjusted`. Declaring `split_adjusted` is rejected.
Corporate actions are not applied to the price or to a paper position.
Paper-book application of stored splits, dividends and renames is owned by
open PRs #479 and #486. `MarketDataGateway.fetch_bars` is unchanged and still
does not consult this mapping. `LIVE_EXECUTION_ENABLED` stays false.
