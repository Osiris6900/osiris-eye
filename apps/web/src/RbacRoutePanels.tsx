import { useCallback, useEffect, useRef, useState } from 'react';
import { authorizationHeader, object, rows, type Row } from './dashboardData';
import { withRequestTimeout } from './requestTimeout';
import { readBoundedJson } from './boundedJson';

/**
 * Dashboard wiring for the 41 formerly shared-token-only GET routes.
 * Backend RBAC (parallel slices): research-read for market (13) +
 * paper (17) + platform/data (4: modules, command-center,
 * observations, as-of) + research/prod (3) + feed (1) = 38;
 * operations for /p2p/status and /p2p/nodes; security for
 * /platform/audit/durable-verify. The dashboard never sends the
 * shared OSIRIS_API_TOKEN: it sends the same role token / MFA
 * Session as every other panel, and these panels only mount for an
 * authorized session (research panels when research_access is
 * allowed; p2p/audit only for operator/security_admin, with an
 * explicit access-denied panel otherwise — see DashboardWorkspace).
 *
 * Only allowlisted summary fields render: scalar fields and row
 * columns are picked from explicit allowlists below, so stored
 * inputs, event/record payloads, peer identity details (node ids,
 * public keys), environment-variable names and secrets are never
 * copied through. A failed/invalid response renders "unavailable"
 * (never an empty state); a valid empty/not-recorded answer renders
 * an explicit "none recorded" state. Any payload claiming live
 * trading/execution, order routing, licensed keyless data or peer
 * relay is rejected whole. Market data is keyless own-node data:
 * licensed=false, peer relay/redistribution not authorized.
 * PAPER-ONLY throughout.
 */

export type RbacGroup =
  | 'market' | 'paper' | 'platform' | 'p2p-audit' | 'research-prod' | 'feed';
export type RbacScope = 'research-read' | 'operations' | 'security';

export type RbacRouteSpec = {
  id: string;
  /** Backend route (without the /api proxy prefix), for docs/grep. */
  route: string;
  title: string;
  group: RbacGroup;
  scope: RbacScope;
  /** Dashboard fetch URL (with /api proxy prefix + default params). */
  url: () => string;
  rowKeys: string[];
  emptyText: string;
  notFoundText?: string;
  /** 503 carries an honest unknown-health body (not an empty state). */
  degradedBody?: boolean;
  kind?: 'p2p-nodes' | 'count-only' | 'bars';
};

const nowIso = () => new Date().toISOString();
const hourAgoIso = () => new Date(Date.now() - 3_600_000).toISOString();
const todayUtc = () => new Date().toISOString().slice(0, 10);
const barsQuery = () => new URLSearchParams({
  symbol: 'BTC-USD', start: hourAgoIso(), end: nowIso(),
}).toString();

export const RBAC_ROUTES: RbacRouteSpec[] = [
  // --- Market data (13, research-read) ---
  { id: 'market-asset-classes', route: 'GET /market-data/asset-classes', title: 'Asset classes', group: 'market', scope: 'research-read', url: () => '/api/market-data/asset-classes', rowKeys: [], emptyText: 'No asset classes recorded.' },
  { id: 'market-global-coverage', route: 'GET /market-data/global-coverage', title: 'Global coverage', group: 'market', scope: 'research-read', url: () => '/api/market-data/global-coverage', rowKeys: ['implemented_public_connectors', 'registered_provider_status'], emptyText: 'No public connectors recorded.' },
  { id: 'market-providers', route: 'GET /market-data/providers', title: 'Market providers', group: 'market', scope: 'research-read', url: () => '/api/market-data/providers', rowKeys: ['providers'], emptyText: 'No market providers registered.' },
  { id: 'market-bars', route: 'GET /market-data/bars', title: 'Provider bars (BTC-USD, last hour)', group: 'market', scope: 'research-read', kind: 'bars', url: () => `/api/market-data/bars?provider=coinbase-public&asset_class=crypto&${barsQuery()}`, rowKeys: ['bars'], emptyText: 'No bars returned for this window. No price is available.' },
  { id: 'market-aggregate-bars', route: 'GET /market-data/aggregate/bars', title: 'Aggregated bars (BTC-USD, last hour)', group: 'market', scope: 'research-read', kind: 'bars', url: () => `/api/market-data/aggregate/bars?providers=coinbase-public,kraken-public&asset_class=crypto&${barsQuery()}`, rowKeys: ['bars', 'aggregated_bars'], emptyText: 'No aggregated bars returned for this window.' },
  { id: 'market-routing-providers', route: 'GET /market-data/routing/providers', title: 'Routing providers', group: 'market', scope: 'research-read', url: () => '/api/market-data/routing/providers', rowKeys: ['providers'], emptyText: 'No routing providers registered.' },
  { id: 'market-routing-bars', route: 'GET /market-data/routing/bars', title: 'Routed bars (BTC-USD, last hour)', group: 'market', scope: 'research-read', kind: 'bars', url: () => `/api/market-data/routing/bars?${barsQuery()}`, rowKeys: ['bars'], emptyText: 'No routed bars returned for this window.' },
  { id: 'market-provider-readiness', route: 'GET /market-data/provider-readiness', title: 'Provider readiness', group: 'market', scope: 'research-read', url: () => '/api/market-data/provider-readiness', rowKeys: ['providers'], emptyText: 'No provider profiles recorded.' },
  { id: 'market-instruments', route: 'GET /market-data/instruments', title: 'Instruments (first 20)', group: 'market', scope: 'research-read', url: () => '/api/market-data/instruments?limit=20', rowKeys: ['instruments'], emptyText: 'No instruments recorded.' },
  { id: 'market-instruments-catalog', route: 'GET /market-data/instruments/catalog', title: 'Instrument catalog', group: 'market', scope: 'research-read', url: () => '/api/market-data/instruments/catalog', rowKeys: ['instruments'], emptyText: 'No instruments in the catalog.' },
  { id: 'market-provider-mapping', route: 'GET /market-data/instruments/provider-mappings/resolve', title: 'Provider mapping (coinbase-public BTC-USD)', group: 'market', scope: 'research-read', url: () => '/api/market-data/instruments/provider-mappings/resolve?provider=coinbase-public&provider_symbol=BTC-USD', rowKeys: [], emptyText: 'No provider mapping recorded.', notFoundText: 'No provider mapping recorded for coinbase-public BTC-USD. This is not a licence.' },
  { id: 'market-calendar-sessions', route: 'GET /market-data/calendars/sessions', title: 'Calendar session (XNYS, today UTC)', group: 'market', scope: 'research-read', url: () => `/api/market-data/calendars/sessions?venue=XNYS&calendar_date=${todayUtc()}`, rowKeys: ['sessions'], emptyText: 'No calendar sessions recorded.', notFoundText: 'No XNYS calendar record for today. Schedule is not verified.' },
  { id: 'market-calendar-status', route: 'GET /market-data/calendars/status', title: 'Calendar status (XNYS, now)', group: 'market', scope: 'research-read', url: () => `/api/market-data/calendars/status?venue=XNYS&at=${encodeURIComponent(nowIso())}`, rowKeys: [], emptyText: 'No calendar status recorded.' },
  // --- Paper execution (17, research-read) ---
  { id: 'paper-snapshot', route: 'GET /paper/execution/snapshot', title: 'Paper execution snapshot', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/snapshot', rowKeys: ['positions', 'orders'], emptyText: 'No paper positions recorded.' },
  { id: 'paper-capital', route: 'GET /paper/execution/capital', title: 'Paper capital', group: 'paper', scope: 'research-read', url: () => `/api/paper/execution/capital?as_of=${encodeURIComponent(nowIso())}`, rowKeys: ['strategies', 'allocations'], emptyText: 'No paper capital allocations recorded.' },
  { id: 'paper-collateral', route: 'GET /paper/execution/collateral', title: 'Paper collateral', group: 'paper', scope: 'research-read', url: () => `/api/paper/execution/collateral?as_of=${encodeURIComponent(nowIso())}`, rowKeys: [], emptyText: 'No paper collateral recorded.' },
  { id: 'paper-counterparties', route: 'GET /paper/execution/counterparties', title: 'Paper counterparties', group: 'paper', scope: 'research-read', url: () => `/api/paper/execution/counterparties?as_of=${encodeURIComponent(nowIso())}`, rowKeys: ['counterparties'], emptyText: 'No paper counterparty exposure recorded.' },
  { id: 'paper-asset-exposure', route: 'GET /paper/execution/asset-exposure', title: 'Paper asset exposure', group: 'paper', scope: 'research-read', url: () => `/api/paper/execution/asset-exposure?as_of=${encodeURIComponent(nowIso())}`, rowKeys: ['exposures', 'asset_classes', 'by_asset_class'], emptyText: 'No paper asset exposure recorded.' },
  { id: 'paper-strategy-pnl', route: 'GET /paper/execution/strategy-pnl', title: 'Paper strategy P&L', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/strategy-pnl', rowKeys: ['strategies'], emptyText: 'No paper strategy P&L recorded.' },
  { id: 'paper-attribution', route: 'GET /paper/execution/attribution', title: 'Paper book attribution', group: 'paper', scope: 'research-read', url: () => `/api/paper/execution/attribution?as_of=${encodeURIComponent(nowIso())}`, rowKeys: ['symbols', 'strategies'], emptyText: 'No paper attribution recorded.' },
  { id: 'paper-reconcile', route: 'GET /paper/execution/reconcile', title: 'Paper reconcile', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/reconcile', rowKeys: ['checks', 'issues'], emptyText: 'No reconciliation issues recorded.' },
  { id: 'paper-reconciliation-report', route: 'GET /paper/execution/reconciliation-report', title: 'Paper reconciliation report', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/reconciliation-report', rowKeys: ['mismatches', 'checks', 'issues'], emptyText: 'No reconciliation mismatches recorded.' },
  { id: 'paper-broker-reconcile', route: 'GET /paper/execution/broker-reconcile', title: 'Paper broker-reconcile history', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/broker-reconcile', rowKeys: ['history', 'runs', 'records'], emptyText: 'No broker-reconciliation history recorded.' },
  { id: 'paper-market-data-quality', route: 'GET /paper/execution/market-data-quality', title: 'Paper market-data quality', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/market-data-quality', rowKeys: ['symbols', 'checks', 'issues'], emptyText: 'No market-data quality issues recorded.' },
  { id: 'paper-surveillance', route: 'GET /paper/execution/surveillance', title: 'Paper surveillance', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/surveillance', rowKeys: ['alerts', 'findings', 'flags'], emptyText: 'No surveillance findings recorded.' },
  { id: 'paper-event-bus', route: 'GET /paper/execution/event-bus', title: 'Paper event bus', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/event-bus', rowKeys: ['consumers', 'streams'], emptyText: 'No event-bus consumers recorded.' },
  { id: 'paper-events', route: 'GET /paper/execution/events/{stream}', title: 'Paper events (paper.orders, dashboard consumer)', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/events/paper.orders?consumer=dashboard-readonly&limit=10', rowKeys: ['events'], emptyText: 'No paper events recorded on paper.orders.' },
  { id: 'paper-events-replay', route: 'GET /paper/execution/events/{stream}/replay', title: 'Paper events replay (paper.orders from 0)', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/events/paper.orders/replay?consumer=dashboard-readonly&from_seq=0&limit=10', rowKeys: ['events'], emptyText: 'No paper events to replay on paper.orders.' },
  { id: 'paper-routes', route: 'GET /paper/execution/routes', title: 'Paper route records', group: 'paper', scope: 'research-read', url: () => '/api/paper/execution/routes', rowKeys: ['routes', 'records'], emptyText: 'No paper route records recorded. No order is sent.' },
  { id: 'paper-ledger-snapshot', route: 'GET /paper/ledger/snapshot', title: 'Paper ledger snapshot', group: 'paper', scope: 'research-read', url: () => '/api/paper/ledger/snapshot', rowKeys: ['positions', 'entries'], emptyText: 'No paper ledger positions recorded.' },
  // --- Platform/data (4 research-read) + audit (1 security) ---
  { id: 'platform-modules', route: 'GET /platform/modules', title: 'Platform modules', group: 'platform', scope: 'research-read', url: () => '/api/platform/modules', rowKeys: ['modules'], emptyText: 'No platform modules recorded.' },
  { id: 'platform-command-center', route: 'GET /platform/command-center', title: 'Platform command center', group: 'platform', scope: 'research-read', url: () => '/api/platform/command-center', rowKeys: ['modules'], emptyText: 'No platform modules recorded.' },
  { id: 'data-observations', route: 'GET /data/observations', title: 'Data observations (market-bars, count only)', group: 'platform', scope: 'research-read', kind: 'count-only', url: () => '/api/data/observations?dataset=market-bars&limit=10', rowKeys: [], emptyText: 'No observations recorded for the market-bars dataset.' },
  { id: 'data-market-as-of', route: 'GET /data/market/as-of', title: 'Market data as-of (market-bars, count only)', group: 'platform', scope: 'research-read', kind: 'count-only', url: () => `/api/data/market/as-of?dataset=market-bars&as_of=${encodeURIComponent(nowIso())}&limit=10`, rowKeys: [], emptyText: 'No market records recorded as of now for market-bars.' },
  { id: 'platform-audit-durable-verify', route: 'GET /platform/audit/durable-verify', title: 'Durable audit verification', group: 'p2p-audit', scope: 'security', url: () => '/api/platform/audit/durable-verify', rowKeys: ['issues'], emptyText: 'No audit-chain issues recorded.' },
  // --- P2P registry (2, operations; counts/status only) ---
  { id: 'p2p-status', route: 'GET /p2p/status', title: 'P2P status (counts only)', group: 'p2p-audit', scope: 'operations', url: () => '/api/p2p/status', rowKeys: [], emptyText: 'No P2P status recorded.' },
  { id: 'p2p-nodes', route: 'GET /p2p/nodes', title: 'P2P nodes (counts only)', group: 'p2p-audit', scope: 'operations', kind: 'p2p-nodes', url: () => '/api/p2p/nodes', rowKeys: [], emptyText: 'No P2P nodes enrolled. Peer identities are never shown.' },
  // --- Research/prod primitives (3, research-read) ---
  { id: 'research-command-snapshot', route: 'GET /research-lab/command/snapshot', title: 'Research-lab command snapshot', group: 'research-prod', scope: 'research-read', degradedBody: true, url: () => '/api/research-lab/command/snapshot', rowKeys: ['modules'], emptyText: 'No research modules recorded.' },
  { id: 'prod-command-health', route: 'GET /prod-services/command/health', title: 'Prod-services command health', group: 'research-prod', scope: 'research-read', degradedBody: true, url: () => '/api/prod-services/command/health', rowKeys: ['services'], emptyText: 'No prod services recorded.' },
  { id: 'prod-calendar-next-open', route: 'GET /prod-services/calendar/next-open', title: 'Next open day (XNYS)', group: 'research-prod', scope: 'research-read', url: () => '/api/prod-services/calendar/next-open?exchange=XNYS', rowKeys: [], emptyText: 'No next-open day recorded.' },
  // --- Feed diagnostics (1, research-read) ---
  // Backend route is /api/v1/market-data/performance; the /api proxy
  // prefix is stripped before forwarding, hence the doubled prefix.
  { id: 'feed-performance', route: 'GET /api/v1/market-data/performance', title: 'Market-feed performance', group: 'feed', scope: 'research-read', url: () => '/api/api/v1/market-data/performance', rowKeys: [], emptyText: 'No feed performance recorded.' },
];

// --- allowlists ------------------------------------------------------------

/** Top-level (and nested-summary) scalar fields that may render. */
const SCALAR_FIELDS = new Set([
  'status', 'state', 'mode', 'reason', 'schema', 'platform', 'engine',
  'provider', 'symbol', 'asset_class', 'venue', 'exchange', 'dataset',
  'as_of', 'generated_at', 'catalog_version', 'count', 'module_count',
  'provider_count', 'configured_provider_count', 'instrument_id',
  'provider_symbol', 'calendar_date', 'date', 'next_open', 'is_open',
  'open_at', 'close_at', 'timezone', 'granularity', 'entitlement',
  'routing_policy', 'connectivity_verified', 'market_data_enabled',
  'live_market_data_enabled', 'live_market_data', 'catalog_persisted',
  'exchange_connectivity_verified', 'global_coverage_complete',
  'real_time_all_markets_verified', 'corporate_actions_applied_to_positions',
  'trading_hours_enforced', 'exchange_weekends_enforced',
  'exchange_holidays_enforced', 'vendor_rights_verified',
  'schedule_verified', 'live_execution', 'live_trading_authorized',
  'execution_enabled', 'order_routing_enabled', 'broker_connected',
  'licensed', 'relay_to_peers_authorized', 'redistribution_authorized',
  'overall_status', 'healthy', 'degraded', 'total', 'research_primitive',
  'independently_verified', 'valid', 'passed', 'durable_storage',
  'append_only_api', 'storage', 'event_count', 'issue_count', 'head_hash',
  'worm_or_privileged_rewrite_protection', 'network_mode',
  'identity_protocol', 'node_count', 'trusted_node_count',
  'public_untrusted_node_count', 'transport_enabled',
  'peer_discovery_enabled', 'distributed_compute_enabled',
  'shared_durable_registry', 'market_data_access',
  'cash', 'equity', 'initial_cash', 'realized_pnl', 'unrealized_pnl',
  'fees', 'slippage', 'gross_exposure', 'net_exposure', 'market_value',
  'cost_basis_gross', 'fill_count', 'order_count', 'position_count',
  'initialized', 'kill_switch_active', 'source', 'source_ledger',
  'marks_available', 'valuation_as_of', 'creditworthiness_assessed',
  'collateral', 'available_cash', 'available', 'used', 'limit',
  'utilization', 'head_seq', 'acked_seq', 'lag', 'dropped', 'stream',
  'next_seq', 'from_seq', 'bars_returned', 'window_start', 'window_end',
  'divergence_bps', 'max_divergence_bps', 'alert_count', 'finding_count',
  'flag_count', 'check_count', 'mismatch_count', 'record_count',
  'entries', 'balance', 'quantity', 'price', 'exposure', 'weight',
  'ticks', 'tick_count', 'messages', 'dropped_ticks', 'latency_ms',
  'uptime_seconds', 'subscribers', 'symbols_tracked',
]);
/** Nested objects whose allowlisted scalars may render (prefixed). */
const NESTED_SUMMARIES = ['metrics', 'account', 'totals', 'summary',
  'health', 'limits', 'usage', 'reconciliation', 'pnl', 'heads'];
/** Array/object fields rendered as a count only. */
const COUNT_FIELDS = new Set([
  'asset_classes', 'implemented_public_connectors',
  'registered_provider_status', 'providers', 'bars', 'aggregated_bars',
  'instruments', 'corporate_actions', 'sessions', 'positions', 'orders',
  'strategies', 'allocations', 'counterparties', 'exposures', 'symbols',
  'checks', 'issues', 'mismatches', 'history', 'runs', 'records',
  'alerts', 'findings', 'flags', 'consumers', 'streams', 'events',
  'routes', 'entries', 'modules', 'nodes', 'services', 'gaps',
]);
/** Row columns that may render. Identity/secret columns are absent. */
const ROW_COLUMNS = new Set([
  'id', 'name', 'label', 'status', 'state', 'category', 'provider',
  'symbol', 'asset_class', 'venue', 'exchange', 'mode', 'available',
  'configured', 'integration_status', 'connectivity_verified',
  'market_data_enabled', 'configured_variable_count',
  'required_variable_count', 'granularity', 'coverage', 'side',
  'quantity', 'average_cost', 'price', 'exposure', 'counterparty',
  'strategy', 'strategy_id', 'realized_pnl', 'unrealized_pnl', 'fees',
  'slippage', 'fills', 'fill_count', 'event_time', 'available_at',
  'open', 'high', 'low', 'close', 'volume', 'seq', 'event_type',
  'stream', 'created_at', 'code', 'severity', 'passed', 'valid',
  'weight', 'market_value', 'currency', 'instrument_id', 'trust_level',
  'acked_seq', 'head_seq', 'lag', 'dropped', 'count', 'total',
]);
/** String-array fields whose short labels may be joined. */
const LABEL_LISTS = new Set(['asset_classes', 'supported_asset_classes']);
/** A true value anywhere rejects the whole payload. */
const DANGEROUS_TRUE = new Set([
  'live_trading_authorized', 'live_execution', 'execution_enabled',
  'order_routing_enabled', 'broker_connected', 'deployment_authorized',
  'relay_to_peers_authorized', 'redistribution_authorized', 'licensed',
]);

const safeLabel = (value: unknown): value is string =>
  typeof value === 'string' && value.length <= 200 &&
  /^[A-Za-z0-9][A-Za-z0-9_ .,:;\/()\-+@]*$/.test(value);
const formatScalar = (key: string, value: unknown): string | null => {
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : null;
  if (typeof value === 'string') {
    if (/^[0-9a-f]{64}$/.test(value)) return `${value.slice(0, 12)}…`;
    return safeLabel(value) ? value : null;
  }
  void key;
  return null;
};
const pretty = (key: string) =>
  key.replaceAll('_', ' ').replace(/^./, c => c.toUpperCase());

function hasDangerousClaim(value: unknown, depth: number, budget: { n: number }): boolean {
  if (depth > 6 || budget.n-- <= 0) return true; // unbounded payload: reject
  const data = object(value);
  if (data) {
    return Object.entries(data).some(([key, item]) =>
      // Strict false only: a coerced claim (licensed: "true" / 1 /
      // "yes" / null) is still a claim, and an unchecked *_verified /
      // coverage-complete claim must never render as "Yes" — the
      // backend contract reports every one of these as false.
      (((DANGEROUS_TRUE.has(key) || key.endsWith('_verified') ||
        key === 'global_coverage_complete') && item !== false)) ||
      hasDangerousClaim(item, depth + 1, budget));
  }
  if (Array.isArray(value)) {
    return value.some(item => hasDangerousClaim(item, depth + 1, budget));
  }
  return false;
}

export type RbacSummary = {
  metrics: [string, string][];
  columns: string[];
  tableRows: string[][];
  empty: boolean;
  unknown: boolean;
};

export function parseRbacSummary(
  spec: RbacRouteSpec, value: unknown,
): RbacSummary | null {
  const data = object(value);
  if (!data || hasDangerousClaim(data, 0, { n: 20_000 })) return null;
  // A stamped snapshot must be current: a stale/future generated_at
  // is not present state, however fresh the fetch felt.
  if (data.generated_at !== undefined) {
    const generated = typeof data.generated_at === 'string' &&
      /(?:Z|[+-]\d{2}:\d{2})$/.test(data.generated_at)
      ? Date.parse(data.generated_at) : NaN;
    if (!Number.isFinite(generated) || generated > Date.now() + 5000 ||
        Date.now() - generated > 300_000) return null;
  }
  const metrics: [string, string][] = [];
  const seen = new Set<string>();
  const addMetric = (label: string, text: string | null) => {
    if (text !== null && !seen.has(label) && metrics.length < 24) {
      seen.add(label); metrics.push([label, text]);
    }
  };
  for (const [key, item] of Object.entries(data)) {
    if (SCALAR_FIELDS.has(key)) addMetric(pretty(key), formatScalar(key, item));
    if (LABEL_LISTS.has(key) && Array.isArray(item) && item.length > 0 &&
        item.length <= 32 && item.every(safeLabel)) {
      addMetric(pretty(key), (item as string[]).join(', '));
    }
    if (COUNT_FIELDS.has(key) && (Array.isArray(item) || object(item))) {
      const n = Array.isArray(item) ? item.length : Object.keys(item as Row).length;
      addMetric(`${pretty(key)} count`, String(n));
    }
    const nested = NESTED_SUMMARIES.includes(key) ? object(item) : null;
    if (nested) {
      for (const [subKey, subItem] of Object.entries(nested)) {
        if (SCALAR_FIELDS.has(subKey)) {
          addMetric(`${pretty(key)} ${subKey.replaceAll('_', ' ')}`,
            formatScalar(subKey, subItem));
        } else if (typeof subItem === 'number' && Number.isFinite(subItem) &&
            /^[a-z][a-z0-9_]{0,63}$/.test(subKey)) {
          // Numeric diagnostics only (e.g. feed metrics, stream heads);
          // nested strings/objects are never copied through.
          addMetric(`${pretty(key)} ${subKey.replaceAll('_', ' ')}`, String(subItem));
        }
      }
    }
  }
  if (spec.kind === 'p2p-nodes') {
    // Counts by trust level only — node ids/public keys never render.
    const nodes = rows(data.nodes);
    if (!Array.isArray(data.nodes) || nodes.length !== data.nodes.length) return null;
    const trusted = nodes.filter(n => n.trust_level === 'trusted').length;
    const untrusted = nodes.filter(n => n.trust_level === 'public_untrusted').length;
    addMetric('Enrolled nodes', String(nodes.length));
    addMetric('Trusted nodes', String(trusted));
    addMetric('Public untrusted nodes', String(untrusted));
    addMetric('Peer identities', 'Withheld (counts only)');
    return { metrics, columns: [], tableRows: [],
      empty: nodes.length === 0, unknown: false };
  }
  if (spec.kind === 'count-only') {
    if (!Array.isArray(data.records)) return null;
    addMetric('Records returned (payloads withheld)', String(data.records.length));
    return { metrics, columns: [], tableRows: [],
      empty: data.records.length === 0, unknown: false };
  }
  // First allowlisted row source with object rows wins.
  let columns: string[] = [];
  let tableRows: string[][] = [];
  let empty = false;
  for (const key of spec.rowKeys) {
    const raw = data[key];
    if (!Array.isArray(raw)) continue;
    if (raw.length === 0) { empty = true; continue; }
    const parsed = rows(raw);
    if (parsed.length !== raw.length) return null;
    columns = [...ROW_COLUMNS].filter(col =>
      parsed.some(row => formatScalar(col, row[col]) !== null ||
        (LABEL_LISTS.has(col) && Array.isArray(row[col])))).slice(0, 6);
    if (columns.length === 0) continue;
    tableRows = parsed.slice(0, 10).map(row => columns.map(col => {
      const item = row[col];
      if (LABEL_LISTS.has(col) && Array.isArray(item) &&
          item.length <= 32 && item.every(safeLabel)) {
        return (item as string[]).join(', ');
      }
      return formatScalar(col, item) ?? 'Unavailable';
    }));
    empty = false;
    break;
  }
  if (spec.kind === 'bars' && Array.isArray(data.bars) && data.bars.length > 0) {
    const last = object(data.bars.at(-1));
    if (last) {
      addMetric('Last recorded close', formatScalar('close', last.close));
      addMetric('Last bar time', formatScalar('event_time', last.event_time));
    }
  }
  const unknown = data.overall_status === 'unknown';
  if (metrics.length === 0 && tableRows.length === 0 && !empty) return null;
  return { metrics, columns, tableRows, empty, unknown };
}

// --- fetching / rendering --------------------------------------------------

type RouteState =
  | { kind: 'loading' }
  | { kind: 'denied' }
  | { kind: 'unavailable' }
  | { kind: 'notfound' }
  | { kind: 'ready'; summary: RbacSummary };

async function fetchRoute(
  spec: RbacRouteSpec, authorization: string, signal: AbortSignal,
): Promise<RouteState> {
  try {
    return await withRequestTimeout(async requestSignal => {
      const response = await fetch(spec.url(), {
        signal: requestSignal, cache: 'no-store',
        headers: { Authorization: authorizationHeader(authorization) },
      });
      if (response.status === 403) return { kind: 'denied' } as RouteState;
      if (response.status === 404 && spec.notFoundText) return { kind: 'notfound' } as RouteState;
      if (!response.ok && !(spec.degradedBody && response.status === 503)) {
        return { kind: 'unavailable' } as RouteState;
      }
      const summary = parseRbacSummary(spec, await readBoundedJson(response));
      return (summary ? { kind: 'ready', summary } : { kind: 'unavailable' }) as RouteState;
    }, 12_000, signal);
  } catch {
    return { kind: 'unavailable' };
  }
}

function RouteSection({ spec, state }: { spec: RbacRouteSpec; state: RouteState }) {
  return <div className="rbac-route">
    <h3>{spec.title} <small>({spec.scope})</small></h3>
    {state.kind === 'loading' && <p role="status">Loading {spec.title}…</p>}
    {state.kind === 'denied' &&
      <p>Access denied for this role ({spec.scope} scope required).</p>}
    {state.kind === 'unavailable' &&
      <p role="status">{spec.title} unavailable. An empty or healthy state is not assumed.</p>}
    {state.kind === 'notfound' && <p>{spec.notFoundText}</p>}
    {state.kind === 'ready' && <>
      {state.summary.unknown &&
        <p role="alert">Health unknown — no registry is configured, so a healthy state is not assumed.</p>}
      {state.summary.metrics.length > 0 &&
        <dl className="dashboard-metrics">{state.summary.metrics.map(([name, value]) =>
          <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>}
      {state.summary.empty && state.summary.tableRows.length === 0 &&
        <p>{spec.emptyText}</p>}
      {state.summary.tableRows.length > 0 &&
        <div className="dashboard-table"><table>
          <caption>{spec.title}</caption>
          <thead><tr>{state.summary.columns.map(col =>
            <th key={col} scope="col">{pretty(col)}</th>)}</tr></thead>
          <tbody>{state.summary.tableRows.map((row, i) =>
            <tr key={i}>{row.map((cell, j) => <td key={j}>{cell}</td>)}</tr>)}</tbody>
        </table></div>}
    </>}
  </div>;
}

const GROUP_TITLES: Record<RbacGroup, string> = {
  market: 'Market data routes (research-read)',
  paper: 'Paper execution routes (research-read)',
  platform: 'Platform & data routes (research-read)',
  'p2p-audit': 'P2P & audit routes (operations/security)',
  'research-prod': 'Research & prod routes (research-read)',
  feed: 'Feed diagnostics (research-read)',
};
const GROUP_NOTES: Record<RbacGroup, string> = {
  market: 'Keyless own-node market data: licensed=false, peer relay/redistribution not authorized. Parameterized routes use BTC-USD / XNYS defaults for the last hour / today.',
  paper: 'Canonical paper book only; no broker account, no real money, no order is sent. Event/record payloads are withheld — counts and summary fields only.',
  platform: 'Stored observation payloads are withheld — counts only. Module registry is research-only; execution is disabled.',
  'p2p-audit': 'Operator/security view. Peer identity details are withheld — counts and status summary only. Enrollment is not independent-host evidence.',
  'research-prod': 'Unknown health is shown as unknown, never as healthy. Calendar is a seeded schedule, not independently verified.',
  feed: 'Paper feed diagnostics only; ticks are not a live-trading authorization.',
};

/**
 * One panel per route group. Fetches every route in the group on
 * mount (and on explicit refresh) with the dashboard role/Session
 * credential. Mounting is auth-gated by DashboardWorkspace.
 */
export function RbacGroupPanel({ group, authorization }: {
  group: RbacGroup; authorization: string;
}) {
  const specs = RBAC_ROUTES.filter(spec => spec.group === group);
  const [states, setStates] = useState<Record<string, RouteState>>({});
  const generation = useRef(0);
  const active = useRef<AbortController | null>(null);
  const load = useCallback(async () => {
    if (!authorization.trim()) { setStates({}); return; }
    const current = ++generation.current;
    // Superseding a load aborts its requests instead of letting a
    // whole group of fetches run on behind the new one.
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    setStates(Object.fromEntries(specs.map(spec => [spec.id, { kind: 'loading' }])));
    const results = await Promise.all(specs.map(async spec =>
      [spec.id, await fetchRoute(spec, authorization, controller.signal)] as const));
    if (current === generation.current) setStates(Object.fromEntries(results));
    // specs is a stable module-level filter per group.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authorization, group]);
  useEffect(() => {
    void load();
    return () => { generation.current += 1; active.current?.abort(); };
  }, [load]);
  const loading = specs.some(spec => (states[spec.id]?.kind ?? 'loading') === 'loading');
  return <section className="panel dashboard-panel" aria-label={GROUP_TITLES[group]}>
    <div className="panel-head"><h2>{GROUP_TITLES[group]}</h2><small>PAPER ONLY</small></div>
    <p className="muted">{GROUP_NOTES[group]}</p>
    <button type="button" disabled={!authorization.trim() || loading} aria-busy={loading}
      onClick={() => { void load(); }}>Refresh {GROUP_TITLES[group]}</button>
    {specs.map(spec => <RouteSection key={spec.id} spec={spec}
      state={states[spec.id] ?? { kind: 'loading' }}/>)}
  </section>;
}

/** Explicit access-denied placeholder (never fetches). */
export function RbacDeniedPanel({ group, requirement }: {
  group: RbacGroup; requirement: string;
}) {
  return <section className="panel dashboard-panel" aria-label={GROUP_TITLES[group]}>
    <div className="panel-head"><h2>{GROUP_TITLES[group]}</h2><small>PAPER ONLY</small></div>
    <p>Access denied for this role. {requirement}</p>
  </section>;
}
