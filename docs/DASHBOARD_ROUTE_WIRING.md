# Dashboard GET-route wiring inventory

Paper-only throughout: `live_trading_authorized=false`, keyless/ghost
own-node data is `licensed=false` with peer relay/redistribution not
authorized. No panel fabricates health: a failed or invalid response
renders "unavailable", and only a valid empty/not-recorded answer may
render "none recorded".

## Count (85 GET routes in `services/quant-api`)

| Disposition | Count |
| --- | ---: |
| Wired in the web dashboard before the #824 slice | 25 |
| Wired by the #824 slice | 16 |
| Wired by the RBAC-41 slice (formerly shared-token-only) | 41 |
| Already projected into the dashboard payload (no direct fetch) | 2 |
| Internal route, deliberately not wired | 1 |
| Shared-token-only routes remaining | 0 |
| **Total** | **85** |

## Wired by the #824 slice (`apps/web/src/RoutePanels.tsx`)

All of these are auth-gated server-side by role/Session RBAC and only
mount inside an authorized dashboard session. Research panels mount
only when the dashboard reports `research_access: allowed`; the
command centre mounts only for `operator`/`security_admin` and still
requires an MFA session server-side (a role token gets an explicit
access-denied state). Only allowlisted summary fields render; stored
inputs, requests, feature values, and results are never copied through.

| Route | Scope | Panel |
| --- | --- | --- |
| `GET /health` | public (no credential sent) | API health; the 503 degraded body renders as degraded, not empty |
| `GET /api/v1/intelligence/dashboard/dedicated/status` | research-read | Dedicated systems gate; `ran=false` is "not recorded", never healthy |
| `GET /research-lab/gated/durable-storage/status` | read_research | Durable storage; unconfigured is shown as not durable |
| `GET /control-plane/attribution` | research-read | Paper strategy attribution |
| `GET /control-plane/execution/tca` | research-read | Paper execution costs (TCA) |
| `GET /control-plane/command-centre` | operations (MFA session) | Command centre summary |
| `GET /control-plane/metrics` | read | Request metrics (allowlisted Prometheus series only) |
| `GET /control-plane/market/regime/oos` | research-read | Regime out-of-sample outcomes (Market Regime page, on request) |
| `GET /control-plane/experiments/{experiment_id}` | research-read | Record lookup (on submit) |
| `GET /control-plane/features/snapshots/{snapshot_id}` | research-read | Record lookup (on submit) |
| `GET /control-plane/model-drift/reports/{report_id}` | research-read | Record lookup (on submit) |
| `GET /control-plane/model-drift/quarantines/{model_id}` | research-read | Record lookup; 404 means no active quarantine recorded |
| `GET /control-plane/shadow/runs/{run_id}` | research-read | Record lookup (on submit) |
| `GET /control-plane/shadow/comparisons/{comparison_id}` | research-read | Record lookup (on submit) |
| `GET /control-plane/signals/{decision_id}` | research-read | Record lookup (on submit) |
| `GET /control-plane/signals/{decision_id}/audit` | research-read | Record lookup (on submit) |

A lookup 404 renders "not recorded with this ID", which is distinct
from a backend failure ("lookup unavailable; absence is not assumed").

## Already projected (2) — no direct fetch needed

- `GET /control-plane/connections/keyless-archive` — the same summary
  is embedded as `keyless_archive` in `GET /control-plane/dashboard`
  and rendered by the keyless archive panel with the honest
  `licensed=false` / no-relay labels.
- `GET /control-plane/telemetry/peers` — peer metrics are embedded as
  `peer_metrics` in the dashboard payload and rendered with freshness
  and local-node-scope checks. A second, weaker direct rendering would
  duplicate that validation.

## Internal, deliberately not wired (1)

- `GET /control-plane/replication/events/{origin}` — operations-scope
  replication export. It returns internal sync event payloads for
  another node to apply; it is not a dashboard read model and must not
  be rendered in a browser. No secret/private-key route exists among
  the GET routes, and none is wired.

## Formerly shared-token-only (41) — now RBAC-wired, 0 remaining

These routes previously sat behind the shared `OSIRIS_API_TOKEN`
middleware, which must not equal any admin role token
(`shared_token_misconfiguration`), so the dashboard session (role
token or MFA Session) could not use them. Backend role-RBAC slices
now gate each router fail-closed, and
`apps/web/src/RbacRoutePanels.tsx` wires all 41 routes into grouped
dashboard panels. The dashboard never sends the shared token; it
sends the same role/Session credential as every other panel.
Research panels mount only when the dashboard reports
`research_access: allowed`; the P2P/audit panel mounts only for an
`operator`/`security_admin` session. Otherwise an explicit
access-denied panel renders and nothing is fetched. Only allowlisted
summary fields render (explicit scalar/column allowlists): peer
identity details (node ids, public keys), stored observation/event
payloads, environment-variable names and secrets are never copied
through — P2P nodes and data observations are counts only. A failed
or invalid response renders "unavailable", never an empty state; a
valid empty/not-recorded answer (including calendar/mapping 404s)
renders an explicit "none recorded" state. The research/prod
command routes answer 503 with an honest unknown-health body, which
renders as health unknown, never healthy. Market data is keyless
own-node data labelled `licensed=false` with peer
relay/redistribution not authorized; a payload claiming live
trading/execution, order routing, licensed data or peer relay is
rejected whole. Parameterized routes use sensible defaults
(BTC-USD last-hour bars, XNYS calendar, `as_of=now` paper views,
`paper.orders` with a read-only dashboard consumer, first-20
instruments, `market-bars` observation counts) and each group panel
refreshes on explicit request. Paper-only throughout.

| Group (panel) | Scope | Routes |
| --- | --- | ---: |
| Market data | research-read | 13 |
| Paper execution | research-read | 17 |
| Platform/data | research-read | 4 |
| Research/prod primitives | research-read | 3 |
| Feed diagnostics | research-read | 1 |
| P2P registry (`/p2p/status`, `/p2p/nodes`) | operations | 2 |
| Durable audit verify (`/platform/audit/durable-verify`) | security | 1 |
| **Total wired** | | **41** |

- Market data (13, research-read): `GET /market-data/asset-classes`,
  `/market-data/global-coverage`, `/market-data/providers`,
  `/market-data/bars`, `/market-data/aggregate/bars`,
  `/market-data/routing/providers`, `/market-data/routing/bars`,
  `/market-data/provider-readiness`, `/market-data/instruments`,
  `/market-data/instruments/catalog`,
  `/market-data/instruments/provider-mappings/resolve`,
  `/market-data/calendars/sessions`, `/market-data/calendars/status`.
- Paper execution (17, research-read): `GET /paper/execution/snapshot`,
  `/paper/execution/capital`, `/paper/execution/collateral`,
  `/paper/execution/counterparties`, `/paper/execution/asset-exposure`,
  `/paper/execution/strategy-pnl`, `/paper/execution/attribution`,
  `/paper/execution/reconcile`, `/paper/execution/reconciliation-report`,
  `/paper/execution/broker-reconcile`,
  `/paper/execution/market-data-quality`, `/paper/execution/surveillance`,
  `/paper/execution/event-bus`, `/paper/execution/events/{stream}`,
  `/paper/execution/events/{stream}/replay`, `/paper/execution/routes`,
  plus `GET /paper/ledger/snapshot`.
- Platform/data (4, research-read): `GET /platform/modules`,
  `/platform/command-center`, `/data/observations`,
  `/data/market/as-of`.
- P2P registry (2, operations): `GET /p2p/status`, `/p2p/nodes`
  (counts/status summary only; peer identities withheld).
- Audit (1, security): `GET /platform/audit/durable-verify`.
- Research/prod primitives (3, research-read):
  `GET /research-lab/command/snapshot`,
  `/prod-services/command/health`, `/prod-services/calendar/next-open`.
- Feed diagnostics (1, research-read):
  `GET /api/v1/market-data/performance` (fetched as
  `/api/api/v1/market-data/performance` because the dashboard `/api`
  proxy prefix is stripped before forwarding).

## Wired before the #824 slice (25)

Admin centre (10): `/admin/overview`, `/admin/monitoring`,
`/admin/operations`, `/admin/network/status`, `/admin/feeds/status`,
`/admin/paper/status`, `/admin/paper`, `/admin/risk/status`,
`/admin/alerts`, `/admin/audit`. Intelligence (2):
`/api/v1/intelligence/dashboard/intelligence-overview`,
`/api/v1/intelligence/dashboard/systems-status`. Control plane (11):
`/control-plane/dashboard`, `/status`, `/incidents/status`, `/jobs`,
`/experiments`, `/connections`, `/connections/keyless-freshness`,
`/market/bars`, `/market/regime`, `/market/views/{kind}`, `/reports`.
Plus `/paper/pipeline/status` and
`/research/market-mechanics/catalog`.
