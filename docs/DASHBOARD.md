# OSIRIS EYE — Dashboard guide (paper-only)

The dashboard (`apps/web`, Vite + React) is a read view over the quant
API's backend snapshot. It is **PAPER-ONLY**: `live_trading_authorized=false`
in every snapshot, live execution is disabled, and no panel places a real
order or connects to a broker account. Values that are missing or
unverified render as **Unavailable** — the dashboard never substitutes a
demo number.

Start/stop and prerequisites live in [QUICKSTART.md](../QUICKSTART.md);
this page covers opening the dashboard, connecting with the analyst
token, and what each overview panel does and does not show.

## 1. Start it, on the computer you will view it on

```bash
bash scripts/quickstart.sh
```

- **Dashboard:** http://127.0.0.1:5173/
- **API health:** http://127.0.0.1:8000/health

`127.0.0.1` is the loopback address: it only opens **on the same
computer** that is running the server. Typing `http://127.0.0.1:5173/`
into a phone browser points at the phone itself, so the dashboard will
not open there. Open it in a browser on the computer running
`scripts/quickstart.sh`. (Ports can be changed with `OSIRIS_WEB_PORT` /
`OSIRIS_API_PORT`; see QUICKSTART.md. Press Ctrl+C in the quickstart
terminal to stop both processes.)

## 2. Connect (auto-connect, or analyst token manually)

**Auto-connect (default quickstart):** when `OSIRIS_ADMIN_TOKENS` is
unset, quickstart mints a one-run analyst token, configures the API
with it, and hands it to the local Vite dev proxy only. Opening
http://127.0.0.1:5173/ on that computer then connects by itself — no
copy-paste, and the token never reaches the browser, a URL, or the
terminal. The connection panel says "Auto-connected via quickstart".
This only works on loopback with the dev server quickstart starts; a
production build has no dev proxy and cannot auto-connect.

**Manual Connect** (preset token, `--api-only`, or any other setup)
works exactly as before:

Backend data is role-gated. The `analyst` role has research-read access
(`read`, `research-read`, `research`); a `viewer` token gets health only
and research panels stay denied. The dashboard does not create a token —
Connect uses the analyst token configured for the API process through
`OSIRIS_ADMIN_TOKENS`, a JSON object mapping role names to token strings.
Each token must be at least 16 characters and distinct per role;
malformed JSON, an unknown role, a short token, or a token shared
between roles fails closed and the API answers `503`.

The dashboard snapshot also needs the control-plane database path.
Set both variables in the same terminal **before** starting, so the API
process inherits them:

```bash
export OSIRIS_CONTROL_DB="$HOME/.osiris-eye/control.sqlite3"
export OSIRIS_ADMIN_TOKENS='{"analyst":"<choose-a-long-random-token>"}'
bash scripts/quickstart.sh
```

Replace the placeholder with your own long random value; do not commit
it or share it. A preset token disables auto-connect, so paste it
manually; with `--api-only`, paste the token quickstart printed. Either
way the value you paste must match the `analyst` token the API process
was started with. Pasting a token while auto-connected switches the
dashboard to that manual authorization.

Then, in the browser on that same computer:

1. Open http://127.0.0.1:5173/
2. Paste the analyst token into the **Dashboard authorization** field
   (placeholder: "Role token or MFA Session"). Paste the bare token
   value; the app sends it as a `Bearer` credential.
3. Click **Connect dashboard**.

On success the connection panel shows the backend snapshot time and
`Role: analyst`. The authorization stays in memory for that browser tab
only — it is not stored — so a reload asks you to connect again
(auto-connect, when active, reconnects by itself on reload).
Snapshots refresh every 30 seconds while the tab is visible; a snapshot
that cannot refresh is withheld as expired after 45 seconds rather than
shown as current. **Refresh dashboard** reloads on demand and
**Disconnect dashboard** clears the authorization from the tab.

If Connect fails: `401` means the pasted value does not match a
configured role token (check for a stale token from an earlier run);
`503` means the API is not configured for dashboard identity/storage
(check `OSIRIS_ADMIN_TOKENS` and `OSIRIS_CONTROL_DB` were exported
before the API started, then restart it). Repeated wrong guesses are
throttled by the API.

## 3. Overview hero — real pipeline data only

The Dashboard page opens with the **Global P2P Network** overview hero
(badge: "Paper Trading · live execution disabled"), wired only to the
real backend snapshot (`GET /control-plane/dashboard`, schema
`osiris.dashboard.v1`). Its KPI row is:

| KPI | Source, and when it shows Unavailable |
|---|---|
| Local connected peers | Local node peer count, only when the local node status is `observed` |
| Enrolled peers | Enrolled-registry count, only when the registry status is `enrolled_registry`; enrollment is **not** a live peer count |
| Verified paper equity | Paper ledger equity, only when the canonical ledger is initialized, reconciliation passes, and fresh marks are available |
| Risk flags | Count from the snapshot's risk projection |
| Keyless freshness | Freshness status of the local keyless archive (`fresh` / `stale` / `unavailable`) |
| Keyless signals | `Allowed (fresh keyless data)` only when the archive is fresh, hash-chain verified, and signals are allowed; otherwise `Withheld` |

Below the KPIs, the hero cards are **Paper Portfolio** (paper equity,
realized P&L and paper fills from the simulated ledger — no real money,
no broker account; balances are withheld until the ledger reconciles
with fresh marks), **Risk Overview** (risk flag count and risk gate; no
portfolio health score is calculated or shown), and **Data Sources**
(registered feed entitlement count, plus the keyless labels below).

## 4. Panels that are unavailable / not connected

These overview cards exist so the layout is honest about what the
pipeline does **not** have yet. They show a status line, never invented
data:

| Panel | What it shows today |
|---|---|
| Peer map | "Peer location telemetry unavailable." There is no evidenced geo source, so no map dots are drawn |
| Live P2P Trades & Order Book | "Source not connected." Peer trades and a P2P order book are not in the pipeline, so none are displayed |
| Network Trust Score | "Source not connected." No trust score is calculated; verified-peer and escrow claims are not asserted |

The same fail-closed rule applies elsewhere on the page: recent
per-peer telemetry is shown only from a fresh local-node report (older
or uncollected metrics are "unavailable", not current), the recorded
research signal panel shows no validated AI score, model confidence,
probability or expected return, and options, volatility surfaces,
regime labels, news and strategy performance appear only when an
evidenced source is connected. Independent-host connectivity and
acceptance remain unverified; nothing on this page is external
evidence or sign-off.

## 5. Other dashboard panels

With an analyst (research-read) connection, the Dashboard page also
shows snapshot panels for the paper account and portfolio attribution,
risk, registered feeds, the **Keyless archive (local, unlicensed)**
panel, network telemetry, systems/control-plane status, incidents,
research jobs and experiments, keyless freshness, API health, dedicated
systems and durable storage gates, request metrics, record lookup, and
role-gated route groups (market, paper, platform, research-prod, feed;
the p2p-audit group additionally requires an `operator` or
`security_admin` session). Panels your role cannot read say access is
denied instead of showing partial data.

## 6. Keyless data labels — licensed=false, no peer relay

Keyless public candles are own-node local research data only. Every
keyless record and the dashboard panels carry the honest labels:

- `licensed=false` — not licensed, not redistributable;
- `relay_to_peers_authorized=false` — **peer relay is not authorized**;
  keyless data is never relayed to peers;
- `live_trading_authorized=false` — never a live-trading authorization.

Stale, missing or chain-unverified series withhold their usable close
and signals. To populate the archive, run a keyless ingest as described
in [QUICKSTART.md](../QUICKSTART.md) and
[KEYLESS_PIPELINE.md](KEYLESS_PIPELINE.md), then refresh the dashboard.

## Where next

- Start/stop, keyless ingest, paper demo, troubleshooting:
  [QUICKSTART.md](../QUICKSTART.md)
- Keyless pipeline details: [KEYLESS_PIPELINE.md](KEYLESS_PIPELINE.md)
- Roles and admin endpoints: [ADMIN_CONTROL_CENTRE.md](ADMIN_CONTROL_CENTRE.md)
- Owner decisions behind the keyless/no-relay labels:
  [OWNER_DECISIONS_2026_12_23.md](OWNER_DECISIONS_2026_12_23.md)
