# Architecture

Licensed market/news/macro/weather sources → ingestion adapters → immutable raw archive (Parquet/object storage) → normalized time-series store → point-in-time features → research/backtest engine → independent risk gate → paper broker → dashboard and audit log.

Python owns research, API contracts and evaluation. Rust is the trust boundary (owner-approved 2026-12-22): P2P networking, cryptography, the risk kernel, and untrusted-input parsing — Python proposes, Rust verifies/approves. TypeScript is the operator-facing web UI. No component currently routes real orders; PAPER-ONLY (`live_trading_authorized=false`). Current status (main through #837 @ `cf9726b`, 2026-12-23): 70-system registry 19 implemented / 51 partial / 0 gap, delivery gates 3 Implemented / 14 Partial / 3 Remaining, 0/33 issues close-ready, 14 keyless sources (`licensed=false`, own-node only). See [../README.md](../README.md#current-status-2026-12-23-main-through-837) and [OWNER_DECISIONS_2026_12_23.md](OWNER_DECISIONS_2026_12_23.md).

Controls: normalize timestamps/timezones; retain source timestamps; prevent look-ahead and survivorship bias; make ingestion idempotent; enforce position/notional/concentration/drawdown/stale-data/kill-switch checks; audit signals, decisions, rejections and simulated fills; never commit secrets.

The six research features are diagnostics only. Gamma is not dealer GEX without OI, contract multiplier, positioning sign and underlying price. Lagged correlation is not causal proof. Regime thresholds require instrument-specific calibration.