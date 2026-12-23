import { render, screen, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import {
  RBAC_ROUTES, RbacDeniedPanel, RbacGroupPanel, parseRbacSummary,
} from '../RbacRoutePanels';

const ok = (data: unknown, status = 200) => ({
  ok: status === 200, status, json: async () => data,
  text: async () => JSON.stringify(data),
});
const fetcher = vi.fn();
beforeEach(() => { fetcher.mockReset(); vi.stubGlobal('fetch', fetcher); });

/** Minimal valid payload per route: allowlisted summary only. */
function payloadFor(url: string): unknown {
  if (url.includes('/market-data/asset-classes')) return {
    asset_classes: ['crypto', 'equity'], catalog_persisted: false,
    exchange_connectivity_verified: false, live_execution: false };
  if (url.includes('/market-data/global-coverage')) return {
    asset_classes: ['crypto'], global_coverage_complete: false,
    real_time_all_markets_verified: false, live_execution: false,
    implemented_public_connectors: [{ provider: 'coinbase-public',
      asset_classes: ['crypto'], granularity: '1m', coverage: 'listed' }],
    registered_provider_status: [{ provider: 'coinbase-public', mode: 'public' }] };
  if (url.includes('/market-data/providers') || url.includes('/routing/providers')) return {
    providers: [{ provider: 'coinbase-public', mode: 'public', available: true,
      supported_asset_classes: ['crypto'],
      credential_reference: 'env:SECRET_NAME_NEVER_RENDERED' }],
    live_execution: false };
  if (url.includes('/bars')) return {
    provider: 'coinbase-public', symbol: 'BTC-USD', mode: 'public',
    entitlement: 'public-data', live_execution: false, licensed: false,
    relay_to_peers_authorized: false,
    bars: [{ symbol: 'BTC-USD', event_time: '2026-12-23T00:00:00+00:00',
      available_at: '2026-12-23T00:01:00+00:00', open: 100, high: 101,
      low: 99, close: 100.5, volume: 3 }] };
  if (url.includes('/provider-readiness')) return {
    provider_count: 1, configured_provider_count: 0,
    connectivity_verified: false, live_market_data_enabled: false,
    live_execution: false,
    providers: [{ provider: 'alpaca', label: 'Alpaca', configured: false,
      integration_status: 'not_configured', connectivity_verified: false,
      market_data_enabled: false, configured_variable_count: 0,
      required_variable_count: 2,
      required_environment_variables: ['OSIRIS_ALPACA_API_KEY'] }] };
  if (url.includes('/instruments/catalog')) return {
    catalog_version: 'v1', count: 1, catalog_persisted: true,
    exchange_connectivity_verified: false, live_execution: false,
    live_trading_authorized: false, corporate_actions: [],
    instruments: [{ instrument_id: 'BTC-USD', symbol: 'BTC-USD',
      asset_class: 'crypto', venue: 'coinbase', status: 'active' }] };
  if (url.includes('/instruments/provider-mappings/resolve')) return {
    instrument_id: 'BTC-USD', provider: 'coinbase-public',
    provider_symbol: 'BTC-USD', vendor_rights_verified: false,
    live_trading_authorized: false };
  if (url.includes('/instruments')) return {
    count: 1, catalog_version: 'v1', catalog_persisted: true,
    exchange_connectivity_verified: false, live_execution: false,
    live_trading_authorized: false,
    instruments: [{ instrument_id: 'BTC-USD', symbol: 'BTC-USD',
      asset_class: 'crypto', venue: 'coinbase', status: 'active' }] };
  if (url.includes('/calendars/sessions')) return {
    venue: 'XNYS', calendar_date: '2026-12-23', schedule_verified: false,
    live_trading_authorized: false, sessions: [] };
  if (url.includes('/calendars/status')) return {
    venue: 'XNYS', status: 'closed', is_open: false,
    schedule_verified: false, live_trading_authorized: false };
  if (url.includes('/paper/execution/snapshot') || url.includes('/paper/ledger/snapshot')) return {
    initialized: true, cash: '900', equity: '1018', fill_count: 1,
    kill_switch_active: false, live_execution: false,
    positions: [{ symbol: 'BTC-USD', quantity: '2', average_cost: '101' }] };
  if (url.includes('/paper/execution/capital')) return {
    equity: '1018', gross_exposure: '202', live_execution: false,
    strategies: [{ strategy: 'sma', exposure: '202', weight: '0.2' }] };
  if (url.includes('/paper/execution/collateral')) return {
    state: 'ready', cash: '900', collateral: '900', live_execution: false };
  if (url.includes('/paper/execution/counterparties')) return {
    gross_exposure: '190', creditworthiness_assessed: false,
    live_execution: false,
    counterparties: [{ counterparty: 'PAPER', exposure: '190' }] };
  if (url.includes('/paper/execution/asset-exposure')) return {
    gross_exposure: '202', live_execution: false,
    exposures: [{ asset_class: 'crypto', exposure: '202', weight: '1' }] };
  if (url.includes('/paper/execution/strategy-pnl')) return {
    realized_pnl: '12.50', live_execution: false,
    strategies: [{ strategy: 'sma', realized_pnl: '12.50', fees: '0.25', fills: 1 }] };
  if (url.includes('/paper/execution/attribution')) return {
    realized_pnl: '12.50', fees: '0.25', live_execution: false,
    symbols: [{ symbol: 'BTC-USD', realized_pnl: '12.50', fees: '0.25' }] };
  if (url.includes('/paper/execution/reconciliation-report')) return {
    passed: true, mismatch_count: 0, live_execution: false, mismatches: [] };
  if (url.includes('/paper/execution/broker-reconcile')) return {
    passed: true, live_execution: false,
    history: [{ status: 'passed', mismatch_count: 0 }] };
  if (url.includes('/paper/execution/reconcile')) return {
    passed: true, live_execution: false, checks: [] };
  if (url.includes('/paper/execution/market-data-quality')) return {
    status: 'ok', live_execution: false, issues: [] };
  if (url.includes('/paper/execution/surveillance')) return {
    status: 'ok', alert_count: 0, live_execution: false, alerts: [] };
  if (url.includes('/paper/execution/event-bus')) return {
    status: 'ok', live_execution: false,
    consumers: [{ stream: 'paper.orders', acked_seq: 1, head_seq: 1, lag: 0 }] };
  if (url.includes('/paper/execution/events/')) return {
    stream: 'paper.orders', status: 'ok', head_seq: 1, acked_seq: 0,
    live_execution: false,
    events: [{ seq: 1, event_type: 'order_filled', stream: 'paper.orders',
      payload: { secret_shape: 'never rendered' } }] };
  if (url.includes('/paper/execution/routes')) return {
    live_execution: false,
    routes: [{ symbol: 'BTC-USD', side: 'BUY', status: 'paper_only' }] };
  if (url.includes('/platform/modules')) return {
    count: 2, execution_enabled: false,
    modules: [{ id: 'market-data', status: 'research_only' },
      { id: 'paper', status: 'research_only' }] };
  if (url.includes('/platform/command-center')) return {
    platform: 'OSIRIS EYE', mode: 'research_only', module_count: 2,
    live_market_data: false, broker_connected: false,
    order_routing_enabled: false, status: 'scaffold',
    modules: [{ id: 'market-data', status: 'research_only' }] };
  if (url.includes('/data/observations') || url.includes('/data/market/as-of')) return {
    dataset: 'market-bars', as_of: '2026-12-23T00:00:00+00:00',
    records: [{ record_key: 'k1', payload: { secret_shape: 'never rendered' } }] };
  if (url.includes('/platform/audit/durable-verify')) return {
    status: 'valid', event_count: 3, issue_count: 0, issues: [],
    storage: 'sqlite', append_only_api: true, durable_storage: true,
    head_hash: 'a'.repeat(64) };
  if (url.includes('/p2p/status')) return {
    network_mode: 'hybrid_p2p_foundation', node_count: 2,
    trusted_node_count: 1, public_untrusted_node_count: 1,
    transport_enabled: false, peer_discovery_enabled: false,
    distributed_compute_enabled: false, shared_durable_registry: false,
    market_data_access: false, live_execution: false };
  if (url.includes('/p2p/nodes')) return {
    live_execution: false,
    nodes: [
      { node_id: 'node-secret-1', public_key: 'pk-never-rendered',
        trust_level: 'trusted' },
      { node_id: 'node-secret-2', public_key: 'pk-never-rendered-2',
        trust_level: 'public_untrusted' }] };
  if (url.includes('/research-lab/command/snapshot')) return ok({
    overall_status: 'unknown', reason: 'module_health_registry_not_configured',
    healthy: null, degraded: null, total: null,
    live_trading_authorized: false, research_primitive: true }, 503);
  if (url.includes('/prod-services/command/health')) return ok({
    overall_status: 'unknown', reason: 'service_health_registry_not_configured',
    healthy: null, degraded: null, total: null,
    live_trading_authorized: false }, 503);
  if (url.includes('/prod-services/calendar/next-open')) return {
    exchange: 'XNYS', next_open: '2026-12-24', schedule_verified: false,
    live_trading_authorized: false };
  if (url.includes('/api/v1/market-data/performance')) return {
    status: 'paper_only', engine: 'validated_paper_feed_v1',
    mode: 'paper_only', live_trading_authorized: false,
    metrics: { ticks: 42, dropped_ticks: 0, subscribers: 1 } };
  throw new Error(`unmocked ${url}`);
}

it('spec covers exactly 41 routes with the RBAC scope split', () => {
  expect(RBAC_ROUTES).toHaveLength(41);
  expect(new Set(RBAC_ROUTES.map(r => r.route)).size).toBe(41);
  expect(RBAC_ROUTES.filter(r => r.scope === 'research-read')).toHaveLength(38);
  expect(RBAC_ROUTES.filter(r => r.scope === 'operations')
    .map(r => r.route)).toEqual(['GET /p2p/status', 'GET /p2p/nodes']);
  expect(RBAC_ROUTES.filter(r => r.scope === 'security')
    .map(r => r.route)).toEqual(['GET /platform/audit/durable-verify']);
  const byGroup = (g: string) => RBAC_ROUTES.filter(r => r.group === g).length;
  expect([byGroup('market'), byGroup('paper'), byGroup('platform'),
    byGroup('p2p-audit'), byGroup('research-prod'), byGroup('feed')])
    .toEqual([13, 17, 4, 3, 3, 1]);
});

it('fetches every one of the 41 routes with the dashboard credential', async () => {
  fetcher.mockImplementation(async (url: string) => {
    const payload = payloadFor(url);
    return (payload as { ok?: boolean }).ok !== undefined
      ? payload : ok(payload);
  });
  render(<>
    <RbacGroupPanel group="market" authorization="t"/>
    <RbacGroupPanel group="paper" authorization="t"/>
    <RbacGroupPanel group="platform" authorization="t"/>
    <RbacGroupPanel group="p2p-audit" authorization="Session s"/>
    <RbacGroupPanel group="research-prod" authorization="t"/>
    <RbacGroupPanel group="feed" authorization="t"/>
  </>);
  expect(await screen.findByText('validated_paper_feed_v1')).toBeInTheDocument();
  expect(await screen.findByText(/licensed=false/)).toBeInTheDocument();
  const urls = fetcher.mock.calls.map(call => String(call[0]));
  expect(urls).toHaveLength(41);
  for (const spec of RBAC_ROUTES) {
    const path = spec.route.replace('GET ', '').replace('{stream}', 'paper.orders');
    expect(urls.some(url => url.includes(path)), spec.route).toBe(true);
  }
  for (const call of fetcher.mock.calls) {
    const auth = (call[1] as { headers: Record<string, string> })
      .headers.Authorization;
    expect(['Bearer t', 'Session s']).toContain(auth);
  }
  // Allowlist: secrets, env names, peer identities, payloads withheld.
  for (const withheld of ['SECRET_NAME_NEVER_RENDERED', 'OSIRIS_ALPACA_API_KEY',
    'node-secret-1', 'pk-never-rendered', 'never rendered']) {
    expect(screen.queryByText(new RegExp(withheld))).not.toBeInTheDocument();
  }
  expect(screen.getByText('Enrolled nodes')).toBeInTheDocument();
  // 503 unknown-health bodies render as unknown, never healthy/empty.
  expect((await screen.findAllByText(/Health unknown/)).length).toBe(2);
});

it('failure is unavailable, valid empty is none-recorded, 404 is not-recorded', async () => {
  fetcher.mockImplementation(async (url: string) => {
    if (url.includes('/p2p/nodes')) return ok({ nodes: [], live_execution: false });
    if (url.includes('/calendars/sessions')) return ok({}, 404);
    if (url.includes('/asset-classes')) return ok({}, 503);
    return ok(payloadFor(url));
  });
  render(<><RbacGroupPanel group="market" authorization="t"/>
    <RbacGroupPanel group="p2p-audit" authorization="t"/></>);
  expect(await screen.findByText(/Asset classes unavailable/)).toBeInTheDocument();
  expect(await screen.findByText(/No XNYS calendar record for today/))
    .toBeInTheDocument();
  expect(await screen.findByText(/No P2P nodes enrolled/)).toBeInTheDocument();
  expect(screen.queryByText(/No asset classes recorded/)).not.toBeInTheDocument();
});

it('403 renders access denied naming the scope; denied panel never fetches', async () => {
  fetcher.mockResolvedValue(ok({}, 403));
  const first = render(<RbacGroupPanel group="p2p-audit" authorization="t"/>);
  expect((await screen.findAllByText(/operations scope required/)).length).toBe(2);
  expect(await screen.findByText(/security scope required/)).toBeInTheDocument();
  first.unmount();
  fetcher.mockClear();
  render(<RbacDeniedPanel group="p2p-audit"
    requirement="P2P status/nodes require operations scope."/>);
  const panel = screen.getByRole('region',
    { name: 'P2P & audit routes (operations/security)' });
  expect(within(panel).getByText(/Access denied for this role/)).toBeInTheDocument();
  expect(fetcher).not.toHaveBeenCalled();
});

it('does not fetch without authorization', () => {
  render(<RbacGroupPanel group="market" authorization=""/>);
  expect(fetcher).not.toHaveBeenCalled();
});

it('parser rejects live/licensed/relay claims and identity-only payloads', () => {
  const spec = RBAC_ROUTES[0];
  expect(parseRbacSummary(spec, {
    asset_classes: ['crypto'], live_trading_authorized: true })).toBeNull();
  expect(parseRbacSummary(spec, {
    asset_classes: ['crypto'], licensed: true })).toBeNull();
  expect(parseRbacSummary(spec, {
    asset_classes: ['crypto'],
    nested: { relay_to_peers_authorized: true } })).toBeNull();
  expect(parseRbacSummary(spec, { secret: 'x' })).toBeNull();
  expect(parseRbacSummary(spec, null)).toBeNull();
  const nodes = RBAC_ROUTES.find(r => r.id === 'p2p-nodes')!;
  const summary = parseRbacSummary(nodes, { live_execution: false, nodes: [
    { node_id: 'n1', public_key: 'pk', trust_level: 'trusted' }] });
  expect(JSON.stringify(summary)).not.toContain('n1');
  expect(JSON.stringify(summary)).not.toContain('pk');
});
