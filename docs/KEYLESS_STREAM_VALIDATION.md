# Keyless stream validation and instrument mapping

Keyless means a public endpoint needs no API key. It does **not** mean
licensed, entitled, redistributable, or relayable to P2P peers, and it never
authorizes live trading. `keyless_stream_validation` validates a keyless
print for **local paper/research use only**; every result keeps
`licensed: false`, `vendor_rights_verified: false`,
`redistribution_authorized: false`, `relay_to_peers_authorized: false` and
`live_trading_authorized: false`.

## Why not the vendor normalizer

`StreamSymbolNormalizer` admits a print only under an operator policy with
`redistribution_rights: permitted`. Keyless data carries no such rights, so
routing it there would require a false claim. The keyless validator instead
checks the mapping itself and labels the use scope
`local_paper_research_only`.

## Mapping rules

- The provider symbol must map, at the **event** time, to exactly one
  canonical instrument in the instrument master. Unmapped, future-effective
  and tied/ambiguous mappings fail closed.
- Asset class, base and quote currency parsed from the provider symbol must
  agree with the canonical instrument. Quote currencies are never conflated:
  Binance `BTCUSDT` (USDT) mapped onto `crypto:PAPER:BTC-USD` (USD) is
  `quote_currency_mismatch`; it is admitted only on a truthful USDT
  canonical instrument.
- Symbols are strict: lowercase or whitespace-padded provider symbols are
  refused rather than silently canonicalized into a different mapping key.
- Kraken is limited to the adapter's explicit USD products (`BTC-USD`,
  `ETH-USD`); there is no USD/USDT substitution.
- Stooq is a daily provider, not a stream: `SPY.US` ingest/read is refused
  with `daily_provider_not_streaming` even if an operator maps it, because
  the daily symbol alone proves neither venue nor currency.

## Seeding and audit

`seed_keyless_mappings(store, effective_at=...)` is opt-in and
effective-dated by the caller. It seeds only the explicit USD spot mappings
(Coinbase/Kraken `BTC-USD` and `ETH-USD` onto the fixture canonical
instruments), is idempotent, and never overwrites a conflicting mapping.
Binance `BTCUSDT` and Stooq `SPY.US` are reported under `not_seeded` with
reasons and stay unmapped until an operator maps them truthfully.

`audit_keyless_mappings(store, as_of=...)` reports each keyless probe symbol
as `mapped_consistent`, `unmapped`, `ambiguous` or `inconsistent`, with a
`mapping_sha256` over the mapping identity and tradability at `as_of`. It
has no side effects and claims no licence.

## Streaming validation

Freshness, future/stale rejection, duplicate/out-of-order detection and
sequence gaps are enforced by `StreamingFeedGate`, one cursor per
(provider, canonical instrument) stream — Coinbase and Kraken prints on the
same canonical pair keep independent sequences, and a gap on one does not
block the other. `read` withholds the price unless the stream is fresh,
still mapped to the same instrument, and still tradable. Admitted ticks are
`raw_unadjusted`, carry the mapping digest and catalog version, and are
never synthesized by the validator.

This is offline validation only: no socket is opened, no peer relay is
authorized, and a passing test is not vendor-rights or release evidence.
Real streaming still needs the provider's terms/entitlement evidence and
the external gates tracked elsewhere.
