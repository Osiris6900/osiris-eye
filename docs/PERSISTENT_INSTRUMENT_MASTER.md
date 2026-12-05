# Persistent Instrument Master

SQLite-backed, provider-neutral catalog for all supported asset classes. Configure
`OSIRIS_INSTRUMENT_DB_PATH`; default: `data/osiris_instruments.sqlite3`.

- `POST /market-data/instruments`: persist a validated version. Body:
  `{"instrument": {...}, "source": "operator", "effective_at": "2025-01-01T00:00:00Z"}`.
- `GET /market-data/instruments`: search by asset_class, venue, symbol, as_of, limit.
- `POST /market-data/instruments/provider-mappings`: append provider-symbol mapping.
- `GET /market-data/instruments/provider-mappings/resolve`: point-in-time mapping resolution.

Metadata versions and mappings are append-only. Existing instrument/effective-time
pairs cannot be overwritten. As-of reads select the latest effective version.
Option contracts require expiry, CALL/PUT and positive strike. Source labels and
recorded timestamps are retained.

This release supports operator/fixture imports only. No licensed vendor instrument
master, exchange calendar, real-time feed, broker connection, or live execution is
configured. Back up the SQLite data volume in deployment.

## Paper-order gate

`services/quant-api/src/osiris_api/instrument_master_fixture.json` is the checked-in
seed. The paper order, fill, and mark paths and `authorize_paper_order` reject an
unknown, halted, delisted, expired, or not-yet-effective instrument, a price off
the tick, and a quantity that is not a lot multiple. Accepted order and fill
journal rows record `instrument_master_version`, the catalog content hash.

`GET /market-data/instruments/catalog` is read-only. It returns that version,
the stored corporate actions, and `live_trading_authorized: false`. Corporate
actions are stored and are not applied to positions by this catalog. Stored
trading hours are a half-open local window on the paper path. Weekend closes
for exchange sessions are enforced. Exchange holidays are not.
`BTC`, `ETH`, `BTC-USD`, `ETH-USD`, and `TEST` use a 10^-1000 research grid so
the existing arbitrary-precision paper ledger still balances. That grid is not
an exchange tick.

## Stream symbol resolution

`InstrumentMasterStore.resolve_unique` is the point-in-time lookup used by
stream admission. A provider symbol that maps to two instruments at the same
effective time is `ambiguous_provider_symbol`. `GET
/market-data/instruments/provider-mappings/resolve` returns that as HTTP 409.
The older `resolve` helper still returns one row and is not the admission
path. See `docs/STREAM_SYMBOL_NORMALIZATION.md`. A resolved symbol is not a
vendor licence.
