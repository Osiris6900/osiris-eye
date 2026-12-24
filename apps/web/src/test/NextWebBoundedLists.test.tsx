import { render, screen, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { DashboardWorkspace } from '../DashboardWorkspace';
import { parsePaperPipelineStatus } from '../PaperPipelinePanel';
import { parseExecutionTca, parseLookup, parseMetrics } from '../RoutePanels';

vi.mock('../LiveCryptoTape', () => ({ default: () => <section aria-label="Live crypto prices"/> }));
vi.mock('../SystemsStatusPanel', () => ({ SystemsStatusPanel: () => <section aria-label="Systems status"/> }));
vi.mock('../PaperPipelinePanel', async importOriginal => {
  const actual = await importOriginal<typeof import('../PaperPipelinePanel')>();
  return { ...actual, PaperPipelinePanel: () => <section aria-label="Paper pipeline"/> };
});
vi.mock('../OpsPanels', () => ({
  ControlPlaneStatusPanel: () => <section aria-label="Control plane status"/>,
  IncidentsPanel: () => <section aria-label="Incidents & kill switch"/>,
  JobsPanel: () => <section aria-label="Research jobs"/>,
  ExperimentsPanel: () => <section aria-label="Experiments"/>,
  KeylessFreshnessPanel: () => <section aria-label="Keyless data freshness"/>,
}));
vi.mock('../RbacRoutePanels', () => ({
  RbacGroupPanel: ({ group }: { group: string }) => <section aria-label={`RBAC ${group}`}/>,
  RbacDeniedPanel: ({ group }: { group: string }) => <section aria-label={`RBAC denied ${group}`}/>,
}));
vi.mock('../RoutePanels', async importOriginal => {
  const actual = await importOriginal<typeof import('../RoutePanels')>();
  return {
    ...actual,
    ApiHealthPanel: () => <section aria-label="API health"/>,
    AttributionPanel: () => <section aria-label="Paper strategy attribution"/>,
    CommandCentrePanel: () => <section aria-label="Command centre"/>,
    DedicatedSystemsPanel: () => <section aria-label="Dedicated systems gate"/>,
    DurableStoragePanel: () => <section aria-label="Research-lab durable storage"/>,
    ExecutionTcaPanel: () => <section aria-label="Paper execution costs (TCA)"/>,
    MetricsPanel: () => <section aria-label="Request metrics"/>,
    RecordLookupPanel: () => <section aria-label="Record lookup"/>,
  };
});

const snapshot = () => ({
  schema: 'osiris.dashboard.v1', generated_at: new Date().toISOString(), role: 'analyst',
  live_trading_authorized: false, research_access: 'allowed',
  network: { schema: 'osiris.admin_network_status.v1', live_trading_authorized: false,
    ingestion_enabled: false, local_live_node: { status: 'unavailable' }, peer_health: { status: 'unavailable' } },
  feeds: { adapter_count: 0, suspended_count: 0, stale_review_count: 0, adapters: [] as unknown[] },
  providers: [{ provider: 'coinbase-public', mode: 'synthetic', available: true, supported_asset_classes: ['crypto'] }],
  paper: { source_ledger: 'canonical_execution', initialized: true, reconciliation: { passed: true },
    cash: '798', pnl: { realized: '0', unrealized: '18', equity: '1018' }, market_value: '220', marks_available: true,
    fill_count: 1, positions: [{ symbol: 'BTC-USD', quantity: '2', average_cost: '101' }] as unknown[],
    recent_fills: [] as unknown[] },
  risk: { flag_count: 0, flags: [] as unknown[], risk_gate: 'enforced', market_value: '220', cost_basis_gross: '202' },
  pipeline: { instrument: 'BTC-USD', proposal: 'none', risk: 'pass', feed: 'stale', order: 'none' },
  portfolio: undefined as unknown,
  peer_metrics: undefined as unknown,
});
const response = (data: unknown) => ({ ok: true, status: 200, json: async () => data });
const fetcher = vi.fn();
beforeEach(() => { fetcher.mockReset(); vi.stubGlobal('fetch', fetcher); });

async function renderDashboard(data: ReturnType<typeof snapshot>) {
  fetcher.mockResolvedValue(response(data));
  render(<DashboardWorkspace page="Dashboard" authorization="fixture-token" onAuthorization={() => {}}/>);
  return screen.findByRole('region', { name: 'Canonical paper account' });
}

it('bounds paper position rendering and says so instead of rendering every row', async () => {
  const data = snapshot();
  data.paper.positions = Array.from({ length: 150 }, (_, i) => (
    { symbol: `SYM-${i}`, quantity: '1', average_cost: '1' }));
  const account = await renderDashboard(data);
  expect(within(account).getByText(/Open paper positions:/)).toHaveTextContent('150');
  expect(within(account).getByText(/Showing the first 100 of 150/)).toBeInTheDocument();
  expect(within(account).queryByText('SYM-149')).not.toBeInTheDocument();
});

it('malformed position/fill rows are unavailable, never a partial or empty book', async () => {
  const data = snapshot();
  data.paper.positions = [{ symbol: 'BTC-USD', quantity: '2', average_cost: '101' }, null];
  data.paper.recent_fills = [null];
  const account = await renderDashboard(data);
  expect(within(account).getByText(/Paper positions unavailable/)).toBeInTheDocument();
  expect(within(account).queryByText('No paper positions recorded.')).not.toBeInTheDocument();
  expect(within(account).getByText(/Recent paper fills unavailable/)).toBeInTheDocument();
});

it('portfolio without a symbols array, or with duplicate symbols, is unavailable not empty', async () => {
  const base = {
    state: 'ready', reconciled_to_account: true, live_execution: false,
    strategy_attributed: false, slippage_attributed: false, source: 'paper_book',
    realized_pnl: '0', fees: '0', unrealized_pnl: '0', price_movement: '0', as_of: new Date().toISOString(),
  };
  const missing = snapshot(); missing.portfolio = { ...base };
  await renderDashboard(missing);
  const panel = screen.getByRole('region', { name: 'Paper portfolio attribution' });
  expect(within(panel).getByText(/Portfolio attribution unavailable/)).toBeInTheDocument();
  expect(within(panel).queryByText(/No symbol P&L recorded/)).not.toBeInTheDocument();
});

it('duplicate portfolio symbols reject the attribution panel', async () => {
  const row = { symbol: 'BTC-USD', realized_pnl: '0', fees: '0', unrealized_pnl: '0', price_movement: '0' };
  const data = snapshot();
  data.portfolio = {
    state: 'ready', reconciled_to_account: true, live_execution: false,
    strategy_attributed: false, slippage_attributed: false, source: 'paper_book',
    realized_pnl: '0', fees: '0', unrealized_pnl: '0', price_movement: '0',
    as_of: new Date().toISOString(), symbols: [row, row],
  };
  await renderDashboard(data);
  const panel = screen.getByRole('region', { name: 'Paper portfolio attribution' });
  expect(within(panel).getByText(/Portfolio attribution unavailable/)).toBeInTheDocument();
});

it('malformed risk flags and feed adapters are unavailable, not silently dropped', async () => {
  const data = snapshot();
  data.risk = { ...data.risk, flag_count: 1, flags: [null] };
  data.feeds = { adapter_count: 1, suspended_count: 0, stale_review_count: 0, adapters: [null] };
  await renderDashboard(data);
  const risk = screen.getByRole('region', { name: 'Risk & alerts' });
  expect(within(risk).getByText(/Risk flags unavailable/)).toBeInTheDocument();
  expect(within(risk).queryByText(/No flags reported/)).not.toBeInTheDocument();
  const feeds = screen.getByRole('region', { name: 'Feed quality & sources' });
  expect(within(feeds).getByText(/Feed adapters unavailable/)).toBeInTheDocument();
});

it('duplicate or malformed peer rows make recent telemetry unavailable', async () => {
  const peer = { peer_id: 'peer-1', connected: true, cryptographically_verified_receipts: 1, unconfirmed_timeouts: 0, disconnects: 0 };
  const data = snapshot();
  data.peer_metrics = { captured_ms: Date.now(), report: {
    schema: 'osiris.peer-metrics.v1', scope: 'local-node-process',
    latency_kind: 'verified_receipt_admission_ack', peers: [peer, peer],
  } };
  await renderDashboard(data);
  const network = screen.getByRole('region', { name: 'Network telemetry' });
  expect(within(network).getByText(/Recent per-peer telemetry unavailable/)).toBeInTheDocument();
  expect(within(network).queryByText('peer-1')).not.toBeInTheDocument();
});

const pipeline = {
  mode: 'offline-paper', live_execution: false, live_trading_authorized: false,
  broker_order_submitted: false, feed: 'valid', proposal: 'approved', risk: 'pass', order: 'filled',
  instrument: 'BTC-USD', timestamp: '2026-11-11T00:00:00Z',
  cash: '899', positions: [{ symbol: 'BTC-USD', quantity: '1', average_cost: '101' }],
  reconciliation: { passed: true, breaks: [] as string[] },
};

it('paper pipeline parser rejects duplicate/unbounded rows and bogus intent', () => {
  expect(() => parsePaperPipelineStatus({ ...pipeline,
    positions: [pipeline.positions[0], pipeline.positions[0]] })).toThrow();
  expect(() => parsePaperPipelineStatus({ ...pipeline,
    positions: Array.from({ length: 1001 }, (_, i) => ({ symbol: `S${i}`, quantity: '1', average_cost: '1' })) })).toThrow();
  expect(() => parsePaperPipelineStatus({ ...pipeline,
    reconciliation: { passed: false, breaks: Array.from({ length: 101 }, (_, i) => `break-${i}`) } })).toThrow();
  expect(() => parsePaperPipelineStatus({ ...pipeline,
    valuation_warnings: Array.from({ length: 101 }, (_, i) => `warn-${i}`) })).toThrow();
  expect(() => parsePaperPipelineStatus({ ...pipeline,
    intent: { side: 'BUY', quantity: -1, reference_price: 100 } })).toThrow();
  expect(() => parsePaperPipelineStatus({ ...pipeline,
    intent: { side: 'BUY', quantity: 1, reference_price: 0 } })).toThrow();
  expect(() => parsePaperPipelineStatus({ ...pipeline, instrument: '' })).toThrow();
  expect(() => parsePaperPipelineStatus({ ...pipeline, timestamp: 'not-a-time' })).toThrow();
});

it('route parsers reject duplicate metrics/orders and unbounded lookup reasons', () => {
  const dupRequests = [
    'osiris_requests_total{component="platform",status_class="2xx"} 1',
    'osiris_requests_total{component="platform",status_class="2xx"} 2',
  ].join('\n');
  expect(parseMetrics(dupRequests)).toBeNull();
  expect(parseMetrics('osiris_p2p_peer_count 1\nosiris_p2p_peer_count 2\n')).toBeNull();

  const order = { client_order_id: 'ord-1', symbol: 'BTC-USD', side: 'BUY', strategy: 'sma',
    status: 'filled', executed_shortfall: '1', executed_shortfall_bps: '1', fill_count: 1 };
  const tca = {
    source: 'canonical-paper-execution-ledger', fill_count: 2, analyzed_fill_count: 2,
    missing_reference_fill_count: 0, reference_coverage_complete: true,
    orders: [order, order],
    totals: { order_count: 2, fill_count: 2, executed_shortfall: '2', executed_shortfall_bps: '1', fees: '0' },
    executed_quantity_only: true, unfilled_opportunity_cost_included: false,
    benchmark_market_data_independently_verified: false, production_calibrated: false, live_execution: false,
  };
  expect(parseExecutionTca(tca)).toBeNull();
  expect(parseExecutionTca({ ...tca, orders: [order],
    totals: { ...tca.totals, order_count: 99 } })).toBeNull();

  expect(parseLookup('model-quarantine', 'model-1', {
    model_id: 'model-1', active: true, independent_review_required: true,
    reasons: Array.from({ length: 33 }, (_, i) => `reason-${i}`),
    report_id: 'rep-1', live_execution: false,
  })).toBeNull();
});
