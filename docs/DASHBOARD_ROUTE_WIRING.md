# Dashboard GET-route wiring inventory

Paper-only throughout: `live_trading_authorized=false`, keyless/ghost
own-node data is `licensed=false` with peer relay/redistribution not
authorized. No panel fabricates health: a failed or invalid response
renders "unavailable", and only a valid empty/not-recorded answer may
render "none recorded".

## Count (85 GET routes in `services/quant-api`)

| Disposition | Count |
| --- | ---: |
| Wired in the web dashboard before this slice | 25 |
| Wired by this slice | 16 |
| Already projected into the dashboard payload (no direct fetch) | 2 |
| Internal route, deliberately not wired | 1 |
| Shared-token-only routes, dispositioned below | 41 |
| **Total** | **85** |

## Wired by this slice (`apps/web/src/RoutePanels.tsx`)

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

## Shared-token-only (41) — dispositioned, not wired

These routes sit behind the shared `OSIRIS_API_TOKEN` middleware in
`main.py`, which by design must not equal any admin role token
(`shared_token_misconfiguration`). The dashboard session holds a role
token or MFA Session, so wiring these routes to it would always fail
with 401 in production — or worse, tempt an operator to paste the
shared API token into the dashboard, broadening its exposure to paper
balances, peer registries, and audit data. They stay unwired until
each router gets its own fail-closed role RBAC (like `/admin/`,
`/control-plane/`, and the intelligence dashboard routes already
have); that is a backend auth change, not a dashboard wiring change.

- Market data (13): `GET /market-data/asset-classes`,
  `/market-data/global-coverage`, `/market-data/providers`,
  `/market-data/bars`, `/market-data/aggregate/bars`,
  `/market-data/routing/providers`, `/market-data/routing/bars`,
  `/market-data/provider-readiness`, `/market-data/instruments`,
  `/market-data/instruments/catalog`,
  `/market-data/instruments/provider-mappings/resolve`,
  `/market-data/calendars/sessions`, `/market-data/calendars/status`.
  The role-gated equivalents (`/control-plane/market/bars`,
  `/control-plane/market/views/{kind}`, dashboard providers) are
  already wired.
- Paper execution (16): `GET /paper/execution/snapshot`, `/capital`,
  `/collateral`, `/counterparties`, `/asset-exposure`,
  `/strategy-pnl`, `/attribution`, `/reconcile`,
  `/reconciliation-report`, `/broker-reconcile`,
  `/market-data-quality`, `/surveillance`, `/event-bus`,
  `/events/{stream}`, `/events/{stream}/replay`, `/routes`, plus
  `GET /paper/ledger/snapshot` (17 with the ledger). Canonical paper
  state is already projected through `/control-plane/dashboard`,
  `/control-plane/attribution`, and `/control-plane/execution/tca`.
- Platform/data (5): `GET /platform/modules`,
  `/platform/command-center`, `/platform/audit/durable-verify`,
  `/data/observations`, `/data/market/as-of`.
- P2P registry (2): `GET /p2p/status`, `/p2p/nodes`. Peer identity
  data stays off the dashboard; local peer telemetry is projected
  through the dashboard payload instead.
- Research/prod primitives (3): `GET /research-lab/command/snapshot`,
  `/prod-services/command/health`, `/prod-services/calendar/next-open`.
  The gated durable-storage status above is the role-gated member of
  this family.
- Feed diagnostics (1): `GET /api/v1/market-data/performance`.

## Wired before this slice (25)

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
