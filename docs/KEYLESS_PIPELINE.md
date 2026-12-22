# Keyless data pipeline

Live public ingest → local archive → dashboard, paper-only.

- **Ingest**: `POST /connections/keyless-ingest` (operations scope) or
  `python scripts/run_keyless_pipeline.py ingest [--hours 3]` performs one
  bounded read-only fetch per provider/symbol through the market gateway's
  public adapters. Default providers are Coinbase and Kraken (the two with
  seeded BTC-USD/ETH-USD mappings); default symbols BTC-USD and ETH-USD.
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

Keyless is **not licensed**: every record and response carries
`licensed=false`, `vendor_rights_verified=false`,
`redistribution_authorized=false`, `relay_to_peers_authorized=false` and
`live_trading_authorized=false`. The archive is local-only research data;
peer relay/redistribution still requires a vendor licence decision.
