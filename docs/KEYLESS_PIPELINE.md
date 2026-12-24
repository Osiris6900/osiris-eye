# Keyless data pipeline

Live public ingest → local archive → dashboard, paper-only.

- **Ingest**: `POST /connections/keyless-ingest` (operations scope) or
  `python scripts/run_keyless_pipeline.py ingest [--hours 3]` performs one
  bounded read-only fetch per provider/symbol through the market gateway's
  public adapters. Default providers are Coinbase and Kraken (the two with
  seeded BTC-USD/ETH-USD mappings); default symbols BTC-USD and ETH-USD.
  19 keyless providers are registered in total
  (`KEYLESS_PROVIDERS` in
  `services/quant-api/src/osiris_api/keyless_connection.py`): the two
  defaults above plus, for explicit selection (probe, dashboard
  connections, archive ingest), `binance-public` (`BTCUSDT`),
  `stooq-daily` (`SPY.US` daily equity history, not an intraday feed),
  `bitstamp-public` and `gemini-public` (BTC-USD crypto),
  `bybit-public` (`BTCUSDT`) and `okx-public` (`BTC-USDT`) — USDT pairs
  are never conflated with USD — and `frankfurter-ecb` (`EUR-USD`, ECB
  daily reference rate, not a tradable quote). Expansion sources
  (live-probed 2026-12-23, explicit selection only): `kucoin-public`
  and `gate-public` (`BTC-USDT`), `htx-public` and `mexc-public`
  (`BTCUSDT`), and `bitfinex-public` (`BTC-USD`, a genuine USD pair).
  Further expansion sources (explicit selection only): `bitget-public`
  and `poloniex-public` (`BTCUSDT`), `cryptocom-public` and
  `bingx-public` (`BTC-USDT`), and `upbit-public` (`BTC-KRW`, a genuine
  KRW pair, never relabelled as a USD market).
  Bybit geo-blocks some regions (HTTP 403) and Binance returns HTTP 451
  in some regions; those probes fail closed as
  `keyless_connection_unavailable`, never fake-connected.
- **Archive**: bars append to a local hash-chained JSONL archive
  (`OSIRIS_KEYLESS_ARCHIVE_PATH`, else
  `services/quant-api/data/keyless-archive.jsonl`, mode 0600). Each record
  binds the previous record's hash; duplicates are skipped; tampering
  breaks verification fail-closed.
- **Dashboard**: `GET /connections/keyless-archive` (research-read) and
  the `keyless_archive` field of `GET /dashboard` project the verified
  archive: per-series bar counts, latest event time and close.
- **Failure honesty**: one provider down → `status: degraded` with the
  failed provider/symbols named; every provider down →
  `keyless_pipeline_unavailable` and nothing is written. A missing archive
  summarizes as `available: false`, never as invented data.
- **Continuous/scheduled ingest**:
  `python scripts/run_keyless_pipeline.py loop [--interval-seconds 60]
  [--max-backoff-seconds 900] [--max-iterations 0] [--hours 1]` repeats the
  bounded ingest. `--max-iterations 0` runs until interrupted (systemd/
  service); a positive count suits cron. After a clean ingest the delay is
  the interval; after a degraded/failed ingest it doubles per consecutive
  failure (`interval × 2, ×4, …`), capped at `--max-backoff-seconds`, and
  resets on the next clean ingest. Total outages are counted and backed
  off, never written or faked. Example cron (bounded, every minute):
  `* * * * * cd /path/to/osiris-eye && python3 scripts/run_keyless_pipeline.py loop --max-iterations 1`
- **Freshness (fail-closed)**: `GET /connections/keyless-freshness`
  (research-read), `python scripts/run_keyless_pipeline.py freshness`
  (exit 0 fresh / 2 otherwise), and the `freshness_status` /
  `signals_allowed` / `stale_series` fields of `GET /dashboard`'s
  `keyless_archive` and `GET /connections/keyless-archive`. Bars are
  1-minute; a series is fresh only if its latest bar is ≤300s old (and not
  future-dated). If any expected Coinbase/Kraken BTC-USD/ETH-USD series is
  missing, stale, future-dated or the chain is broken:
  `signals_allowed=false`, stale series withhold `usable_close` (the
  labelled-stale `latest_close` is diagnosis only), and signal code must
  gate on `require_fresh_keyless()` which raises `keyless_data_stale` /
  `keyless_data_unavailable`. No existing signal path consumes the archive
  yet; this gate is the contract for any that does. Fresh ≠ licensed.

Keyless is **not licensed**: every record and response carries
`licensed=false`, `vendor_rights_verified=false`,
`redistribution_authorized=false`, `relay_to_peers_authorized=false` and
`live_trading_authorized=false`. The archive is local-only research data.
Per the owner decision of 2026-12-23
([OWNER_DECISIONS_2026_12_23.md](OWNER_DECISIONS_2026_12_23.md)), the
network runs on keyless ghost data for the owner's own use with no vendor
licence purchased, own-node only; peer relay/redistribution would still
require a real vendor licence and a new decision, and licence-gated
acceptance items (gate T09) remain unsatisfied.
