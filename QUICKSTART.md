# OSIRIS EYE — Quickstart (paper-only)

Research + paper trading only. `live_trading_authorized=false` everywhere:
no broker connection, no live order routing, no exchange credentials needed.

## Prerequisites

- Python **3.11+** (`services/quant-api/pyproject.toml`: `requires-python >=3.11`)
- Node.js **24 LTS** (`apps/web/package.json`: `engines.node >=24`, matches CI)
- Rust (`cargo`) only if you want the risk-kernel / P2P node tests — not
  needed for the dashboard + API below.
- git

## 1. Clone

```bash
git clone https://github.com/Osiris6900/osiris-eye.git
cd osiris-eye
```

## 2. One-command start (installs + runs API and dashboard)

```bash
bash scripts/quickstart.sh
```

This creates `services/quant-api/.venv`, installs the API package
(`pip install -e services/quant-api`), runs `npm ci` in `apps/web` if
`node_modules` is missing, then starts both processes:

- **Dashboard:** http://127.0.0.1:5173/
- **API health:** http://127.0.0.1:8000/health
- **API docs:** http://127.0.0.1:8000/docs

Variants: `bash scripts/quickstart.sh --api-only` or `--web-only`.
Ports: `OSIRIS_API_PORT=8001 OSIRIS_WEB_PORT=5174 bash scripts/quickstart.sh`.
Skip reinstalls on later runs: `OSIRIS_QUICKSTART_SKIP_INSTALL=1`.

**Dashboard auto-connect:** if `OSIRIS_ADMIN_TOKENS` is not set,
quickstart generates a strong **analyst** token for this run only
(read-only research access; paper-only,
`live_trading_authorized=false`), configures the API with it, and
hands it to the local Vite dev proxy only — the dashboard
**auto-connects** with no copy-paste, and the token is never printed,
never sent to the browser, and never in a URL. Manual Connect still
works: paste any configured role token into the Connect box and it
takes over. Quickstart also defaults `OSIRIS_CONTROL_DB` to
`data/control.sqlite3` in the repo (gitignored) when it is not set —
without it the dashboard route fails closed with
`503 control_plane_not_configured` even with a valid token; set the
variable yourself to use a different control-plane store. With `--api-only` there is no dashboard to auto-connect,
so quickstart instead prints the token once in the terminal as
`Dashboard Connect token (analyst, this run only): …` for a manual
Connect. **Ye token share/screenshot mat karo** (do not share or
screenshot it): anyone holding it can read this local API as analyst
while it runs. Restarting quickstart mints a new token. To keep a
stable token instead, set it yourself before starting — quickstart
then leaves it untouched, never prints it, and does not auto-connect
(paste your token in the Connect box as before):

```bash
export OSIRIS_ADMIN_TOKENS='{"analyst":"<your-own-strong-token-at-least-16-chars>"}'
bash scripts/quickstart.sh
```

`--web-only` starts no API, so it generates no token; use the token
configured on the API you are connecting to.

## 3. Stop

Press **Ctrl+C** in the quickstart terminal — it terminates both the API
and the dashboard. (Verify: `curl http://127.0.0.1:8000/health` then fails.)

## Manual start (same commands the script runs)

```bash
# Terminal 1 — API
cd services/quant-api
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e '.[dev]'          # [dev] adds pytest/httpx/ruff for tests
uvicorn osiris_api.main:app --host 127.0.0.1 --port 8000

# Terminal 2 — dashboard (proxies /api to 127.0.0.1:8000, see apps/web/vite.config.ts)
cd apps/web
npm ci
npm run dev -- --host 127.0.0.1 --port 5173
```

Optional durable DB location: `export OSIRIS_DB_PATH=/path/to/osiris_research.sqlite3`
before starting the API (default is a local SQLite file under the API dir).

## Keyless public data (no API keys, not licensed)

Coinbase/Kraken public candles (the defaults) into a local hash-chained
archive. 19 keyless sources are registered in total — the defaults plus
`binance-public`, `stooq-daily`, `bitstamp-public`, `gemini-public`,
`bybit-public`, `okx-public`, `frankfurter-ecb`, `kucoin-public`,
`gate-public`, `htx-public`, `bitfinex-public`, `mexc-public`,
`bitget-public`, `poloniex-public`, `cryptocom-public`, `bingx-public`,
and `upbit-public` for explicit selection. Every record carries `licensed=false`,
`relay_to_peers_authorized=false`, `live_trading_authorized=false` —
own-node local research only, never relayed to peers (owner decision
2026-12-23: [docs/OWNER_DECISIONS_2026_12_23.md](docs/OWNER_DECISIONS_2026_12_23.md)).
Details: [docs/KEYLESS_PIPELINE.md](docs/KEYLESS_PIPELINE.md).

```bash
# From repo root, after step 2 (or any Python 3.11+):
python3 scripts/run_keyless_pipeline.py summary   # archive status; available:false until first ingest
python3 scripts/run_keyless_pipeline.py ingest    # one bounded live fetch (default --hours 3)
python3 scripts/run_keyless_pipeline.py summary   # now shows per-series bar counts
```

Archive path: `OSIRIS_KEYLESS_ARCHIVE_PATH`, else
`services/quant-api/data/keyless-archive.jsonl` (mode 0600).
If one provider is down the result is `status: degraded` naming it; if all
are down, nothing is written — data is never invented.

The dashboard's **Keyless archive (local, unlicensed)** panel shows this
archive (records, hash-chain state, per-series freshness) next to the
canonical paper positions and network telemetry. Stale/missing series
withhold their usable close and signals; the panel never upgrades the
`licensed=false` / no-peer-relay labels. The same projections are at
`GET /control-plane/dashboard` (`keyless_archive`, `paper.positions`,
`network`), `GET /control-plane/connections/keyless-archive`,
`GET /control-plane/connections/keyless-freshness`,
`GET /admin/paper` and `GET /admin/network/status` (authenticated;
research data needs a research role, viewers get health only).

## Paper demo (simulated fills, no real orders)

Fastest end-to-end check — stdlib only, no install, deterministic synthetic
fixture (not market data): signal → risk → paper order → PnL, with a
fail-closed kill switch.

```bash
python3 scripts/paper_demo.py                 # buy+sell paper fills, PnL JSON
python3 scripts/paper_demo.py --kill-switch   # refuses, exit 2, zero orders
```

Fuller acceptance run needs the API package installed (step 2 creates the
venv). Offline fixture run first — deterministic, no network:

```bash
services/quant-api/.venv/bin/python scripts/run_market_paper_acceptance.py \
  --output /tmp/paper-offline.json
# Expect: {"passed": true, "mode": "offline_fixture", ...}

# Same pipeline against live public Coinbase candles:
services/quant-api/.venv/bin/python scripts/run_market_paper_acceptance.py \
  --live-data --output /tmp/paper-public.json
```

Scope and limits: [docs/PAPER_PIPELINE_ACCEPTANCE.md](docs/PAPER_PIPELINE_ACCEPTANCE.md).
Paper fills use closed-candle prices + explicit fees; this does not prove
execution realism or profitability.

## Tests (optional)

```bash
cd services/quant-api && .venv/bin/python -m pytest   # API tests
cd apps/web && npm test && npm run build              # dashboard tests + build
cd crates/risk-kernel && cargo test                   # Rust risk kernel (needs cargo)
```

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `ModuleNotFoundError: No module named 'fastapi'` running a `scripts/*.py` | You used system Python before installing. Run step 2 once, then use `services/quant-api/.venv/bin/python`. (`run_keyless_pipeline.py` is the exception — stdlib only.) |
| `/health` shows `"status":"degraded"`, `clock_health.reason: "sync_unknown"` | Expected on a fresh host: clock offset is unverified, so `orders_fail_closed: true`. Dashboard/research still work; paper orders stay blocked until clock health is established. This is fail-closed by design, not a crash. |
| Dashboard does not auto-connect / Connect rejects the token | Auto-connect only happens when quickstart minted the token itself (default mode, `OSIRIS_ADMIN_TOKENS` unset) and the dashboard is opened on the same computer at 127.0.0.1. If you set `OSIRIS_ADMIN_TOKENS` yourself, paste your configured analyst token; with `--api-only`, paste the exact `Dashboard Connect token` printed by the currently running quickstart (a restart mints a new one). A malformed/short preset fails closed. |
| Dashboard loads but data panels are empty/stale | API not running or wrong port. Check http://127.0.0.1:8000/health; if the API is elsewhere, start the web app with `OSIRIS_API_TARGET=http://127.0.0.1:<port> npm run dev`. |
| `Port 5173 is already in use` / address in use on 8000 | Another copy is running. Stop it (Ctrl+C in its terminal) or use `OSIRIS_API_PORT` / `OSIRIS_WEB_PORT` (step 2). |
| `npm ci` fails / engine warnings | Node is not 24 LTS. Install Node 24, delete `apps/web/node_modules`, rerun. |
| Keyless `summary` says `available: false, records: 0` | No ingest yet — run `ingest` (needs internet). `degraded`/`keyless_pipeline_unavailable` means the public provider(s) were unreachable; retry later, nothing was written. |
| Binance ticker panel stays blank | It uses Binance's public WebSocket; network/exchange availability decides. It never feeds research or order routing. |
| `cargo: command not found` | Rust not installed — only needed for `crates/risk-kernel` and `services/p2p-node`, not for this quickstart. |

## Where next

- Architecture: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- API + data integration: [docs/DATA_API_INTEGRATION.md](docs/DATA_API_INTEGRATION.md)
- Keyless pipeline: [docs/KEYLESS_PIPELINE.md](docs/KEYLESS_PIPELINE.md)
- Paper pipeline: [docs/PAPER_PIPELINE_ACCEPTANCE.md](docs/PAPER_PIPELINE_ACCEPTANCE.md)
- Current status (main through #921 @ `57cbec2` as verified 2026-12-26;
  registry 19/51/0, gates 3 Implemented / 14 Partial / 3 Remaining,
  keyless 19 sources `licensed=false`, 0 open issues — closure is not
  acceptance or signoff):
  [README.md](README.md#current-status-2026-12-26-main-through-921),
  [docs/SYSTEMS_70_MAP.md](docs/SYSTEMS_70_MAP.md),
  [docs/OWNER_DECISIONS_2026_12_23.md](docs/OWNER_DECISIONS_2026_12_23.md)
- License: AGPL-3.0, see [LICENSE](LICENSE)
