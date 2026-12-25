import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { App } from '../main';
import { DashboardWorkspace } from '../DashboardWorkspace';
import { parseBars, parseDashboard, parseSignalProvenance } from '../dashboardData';
it.each([
  ['binance-public', 'crypto', 'BTCUSDT'], ['stooq-daily', 'equity', 'AAPL.US'],
] as const)('uses the saved keyless source %s for a newly opened chart', async (provider, assetClass, symbol) => {
  const data = {
    ...snapshot(),
    providers: [{ provider, mode: 'public', available: true, supported_asset_classes: [assetClass] }],
    connection_options: { version: 2, preferences: { mode: 'ghost', broker: 'none', data_provider: provider } },
  };
  fetcher.mockResolvedValue(response(data));
  render(<Connected/>);
  const chart = await screen.findByRole('region', { name: 'Market chart' });
  expect(within(chart).getByLabelText('Provider')).toHaveValue(provider);
  expect(within(chart).getByLabelText('Asset class')).toHaveValue(assetClass);
  expect(within(chart).getByLabelText('Symbol')).toHaveValue(symbol);
  expect(within(chart).getByLabelText('History window')).toHaveValue(provider === 'stooq-daily' ? '720' : '1');
  // Overview chart auto-loads its real bars: dashboard + bars = 2.
  // Wait for the bars fetch instead of racing the auto-load effect.
  await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
});

vi.mock('../LiveCryptoTape', () => ({ default: () => <section aria-label="Live crypto prices"/> }));
// Systems status has its own fetch + tests; stub it so dashboard
// fetch-sequence assertions stay about the dashboard snapshot.
vi.mock('../SystemsStatusPanel', () => ({ SystemsStatusPanel: () => <section aria-label="Systems status"/> }));
// Paper pipeline has its own fetch + tests; stub it here and assert mounting only.
vi.mock('../PaperPipelinePanel', () => ({ PaperPipelinePanel: () => <section aria-label="Paper pipeline"/> }));
// Ops panels have their own fetch + tests; stub them here likewise.
vi.mock('../OpsPanels', () => ({
  ControlPlaneStatusPanel: () => <section aria-label="Control plane status"/>,
  IncidentsPanel: () => <section aria-label="Incidents & kill switch"/>,
  JobsPanel: () => <section aria-label="Research jobs"/>,
  ExperimentsPanel: () => <section aria-label="Experiments"/>,
  KeylessFreshnessPanel: () => <section aria-label="Keyless data freshness"/>,
}));
// RBAC route panels have their own fetch + tests; stub mounting only.
vi.mock('../RbacRoutePanels', () => ({
  RbacGroupPanel: ({ group }: { group: string }) =>
    <section aria-label={`RBAC ${group}`}/>,
  RbacDeniedPanel: ({ group }: { group: string }) =>
    <section aria-label={`RBAC denied ${group}`}/>,
}));
// Route panels have their own fetch + tests; stub them here likewise.
vi.mock('../RoutePanels', () => ({
  ApiHealthPanel: () => <section aria-label="API health"/>,
  AttributionPanel: () => <section aria-label="Paper strategy attribution"/>,
  CommandCentrePanel: () => <section aria-label="Command centre"/>,
  DedicatedSystemsPanel: () => <section aria-label="Dedicated systems gate"/>,
  DurableStoragePanel: () => <section aria-label="Research-lab durable storage"/>,
  ExecutionTcaPanel: () => <section aria-label="Paper execution costs (TCA)"/>,
  MetricsPanel: () => <section aria-label="Request metrics"/>,
  RecordLookupPanel: () => <section aria-label="Record lookup"/>,
}));
const snapshot = () => ({
  schema: 'osiris.dashboard.v1', generated_at: new Date().toISOString(), role: 'analyst',
  live_trading_authorized: false, research_access: 'allowed',
  network: { schema: 'osiris.admin_network_status.v1', live_trading_authorized: false,
    ingestion_enabled: false, local_live_node: { status: 'unavailable' }, peer_health: { status: 'unavailable' } },
  keyless_archive: { schema: 'osiris.keyless-archive-summary.v1', access: 'keyless',
    available: true, chain_verified: true, records: 8, freshness_status: 'stale',
    fresh: false, signals_allowed: false, stale_series: ['kraken-public:ETH-USD'],
    licensed: false, redistribution_authorized: false, relay_to_peers_authorized: false,
    live_trading_authorized: false, live_execution: false,
    series: [
      { provider: 'coinbase-public', symbol: 'BTC-USD', bars: 2, latest_event_time: new Date().toISOString(),
        latest_close: 100.5, usable_close: 100.5, fresh: true, stale: false, reason: 'fresh' },
      { provider: 'kraken-public', symbol: 'ETH-USD', bars: 0, latest_event_time: null,
        latest_close: null, usable_close: null, fresh: false, stale: true, reason: 'missing_series' },
    ] },
  feeds: { adapter_count: 0, suspended_count: 0, stale_review_count: 0, adapters: [] },
  providers: [{ provider: 'coinbase-public', mode: 'synthetic', available: true, supported_asset_classes: ['crypto'] }],
  paper: { source_ledger: 'canonical_execution', initialized: true, reconciliation: { passed: true },
    cash: '798', pnl: { realized: '0', unrealized: '18', equity: '1018' }, market_value: '220', marks_available: true,
    fill_count: 1, positions: [{ symbol: 'BTC-USD', quantity: '2', average_cost: '101' }], recent_fills: [] },
  risk: { flag_count: 0, flags: [] as { severity: string; message: string }[], risk_gate: 'enforced', market_value: '220', cost_basis_gross: '202' },
  pipeline: { instrument: 'BTC-USD', proposal: 'approved', risk: 'pass', feed: 'stale', order: 'filled',
    source: 'offline-fixture', timestamp: new Date().toISOString(), strategy: { id: 'momentum-v1', type: 'momentum', side: 'BUY' } },
});
const response = (data: unknown, status = 200) => ({ ok: status === 200, status, json: async () => data });
const fetcher = vi.fn();
beforeEach(() => { fetcher.mockReset(); vi.stubGlobal('fetch', fetcher); localStorage.clear(); sessionStorage.clear(); });

function Connected({ page = 'Dashboard' }: { page?: string }) {
  const [auth, setAuth] = useState('fixture-token');
  return <DashboardWorkspace page={page} authorization={auth} onAuthorization={setAuth}/>;
}

it('never claims connection or shows financial demo values before authorization', async () => {
  // The loopback auto-connect probe fails (no quickstart proxy), so the
  // manual Connect box stays and no data is claimed.
  fetcher.mockRejectedValue(new Error('offline'));
  render(<App/>);
  expect(await screen.findByText(/Auto-connect try ho raha hai/)).toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(fetcher.mock.calls[0][1].headers).toEqual({});
  for (const value of ['24,198.60', '+₹7,42,360', 'AI Research · Ready', 'Database · Connected', '82%']) {
    expect(screen.queryByText(value)).not.toBeInTheDocument();
  }
});

it('uses shared in-memory authorization and renders canonical values with provenance', async () => {
  fetcher.mockResolvedValue(response(snapshot()));
  render(<App/>);
  fireEvent.change(screen.getByLabelText('Dashboard authorization'), { target: { value: 'fixture-token' } });
  fireEvent.click(screen.getByRole('button', { name: 'Connect dashboard' }));
  const account = await screen.findByRole('region', { name: 'Canonical paper account' });
  expect(within(account).getByText('798')).toBeInTheDocument();
  expect(within(account).getByText('1018')).toBeInTheDocument();
  expect(screen.getByText(/Backend snapshot:/)).toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledWith('/api/control-plane/dashboard', expect.objectContaining({
    headers: { Authorization: 'Bearer fixture-token' }, cache: 'no-store',
  }));
  expect(localStorage.length).toBe(0); expect(sessionStorage.length).toBe(0);
  fireEvent.click(screen.getByRole('button', { name: 'Paper Trading' }));
  expect(screen.getByRole('region', { name: 'Canonical paper account' })).toBeInTheDocument();
  expect(screen.queryByRole('region', { name: 'Feed quality & sources' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Disconnect dashboard' }));
  expect(screen.queryByText('798')).not.toBeInTheDocument();
});

it('auto-connects via quickstart with no token in the browser', async () => {
  fetcher.mockResolvedValue(response(snapshot()));
  render(<DashboardWorkspace page="Dashboard" authorization="" onAuthorization={() => {}}/>);
  const account = await screen.findByRole('region', { name: 'Canonical paper account' });
  expect(within(account).getByText('798')).toBeInTheDocument();
  expect(screen.getByText(/Auto-connected via quickstart/)).toBeInTheDocument();
  // Every request went out header-less; the dev proxy injects server-side.
  for (const call of fetcher.mock.calls) expect(call[1].headers).toEqual({});
  expect(localStorage.length).toBe(0); expect(sessionStorage.length).toBe(0);
  fireEvent.click(screen.getByRole('button', { name: 'Disconnect dashboard' }));
  expect(screen.queryByText('798')).not.toBeInTheDocument();
  expect(screen.getByText(/Connect with configured authorization/)).toBeInTheDocument();
});

it('retries auto-connect until the API child is ready', async () => {
  vi.useFakeTimers();
  try {
    fetcher.mockRejectedValueOnce(new Error('api not ready yet'))
      .mockResolvedValue(response(snapshot()));
    render(<DashboardWorkspace page="Dashboard" authorization="" onAuthorization={() => {}}/>);
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
    expect(screen.getByText(/Auto-connect try ho raha hai/)).toBeInTheDocument();
    await vi.advanceTimersByTimeAsync(3_000);
    await vi.waitFor(() => expect(screen.getByText(/Auto-connected via quickstart/)).toBeInTheDocument());
    expect(screen.getByText('798')).toBeInTheDocument();
  } finally { vi.useRealTimers(); }
});

it('manual Connect still works when auto-connect is unavailable', async () => {
  fetcher.mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValue(response(snapshot()));
  function Manual() {
    const [auth, setAuth] = useState('');
    return <DashboardWorkspace page="Dashboard" authorization={auth} onAuthorization={setAuth}/>;
  }
  render(<Manual/>);
  expect(await screen.findByText(/Auto-connect try ho raha hai/)).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('Dashboard authorization'), { target: { value: 'fixture-token' } });
  fireEvent.click(screen.getByRole('button', { name: 'Connect dashboard' }));
  expect(await screen.findByText('798')).toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledWith('/api/control-plane/dashboard', expect.objectContaining({
    headers: { Authorization: 'Bearer fixture-token' },
  }));
});

it.each([401, 403, 503])('clears old account values when refresh fails with HTTP %i', async status => {
  fetcher.mockResolvedValueOnce(response(snapshot())).mockResolvedValueOnce(response({}, status));
  render(<Connected/>);
  await screen.findByText('798');
  fireEvent.click(screen.getByRole('button', { name: 'Refresh dashboard' }));
  expect(screen.queryByText('798')).not.toBeInTheDocument();
  await screen.findByRole('alert');
  expect(screen.queryByText('1018')).not.toBeInTheDocument();
});

it('withholds corrupt account values and unmarked valuations without hiding risk failures', async () => {
  const bad = snapshot();
  bad.paper.reconciliation.passed = false; bad.paper.cash = '999999';
  bad.risk.flags = [{ severity: 'critical', message: 'Paper reconciliation failed' }];
  bad.risk.flag_count = 1;
  fetcher.mockResolvedValue(response(bad));
  const view = render(<Connected/>);
  await screen.findByText(/Verified paper accounting unavailable/);
  expect(screen.queryByText('999999')).not.toBeInTheDocument();
  expect(screen.getByText(/Paper reconciliation failed/)).toBeInTheDocument();
  view.unmount();
  const unmarked = snapshot(); unmarked.paper.marks_available = false;
  fetcher.mockResolvedValue(response(unmarked)); render(<Connected/>);
  const account = await screen.findByRole('region', { name: 'Canonical paper account' });
  expect(within(account).getByText('798')).toBeInTheDocument();
  expect(within(account).queryByText('1018')).not.toBeInTheDocument();
  expect(within(account).queryByText('18')).not.toBeInTheDocument();
});

it('does not accept delayed data from the previous identity after an authorization change', async () => {
  let finish: (value: unknown) => void = () => {};
  fetcher.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
    .mockResolvedValueOnce(response({}, 403));
  const view = render(<DashboardWorkspace page="Dashboard" authorization="old-token" onAuthorization={() => {}}/>);
  view.rerender(<DashboardWorkspace page="Dashboard" authorization="new-token" onAuthorization={() => {}}/>);
  await screen.findByText('Access denied for this role.');
  await act(async () => { finish(response(snapshot())); });
  expect(screen.queryByText('798')).not.toBeInTheDocument();
  expect(fetcher.mock.calls[0][1].signal.aborted).toBe(true);
});

it('aborts slow requests and reports a timeout instead of retaining balances', async () => {
  vi.useFakeTimers();
  fetcher.mockImplementation((_url, options) => new Promise((_resolve, reject) => {
    options.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
  }));
  render(<Connected/>);
  await act(async () => { await vi.advanceTimersByTimeAsync(12_001); });
  expect(screen.getByRole('alert')).toHaveTextContent('timed out');
});

it('prevents overlapping polling and clears the previous snapshot when polling starts', async () => {
  vi.useFakeTimers(); fetcher.mockResolvedValue(response(snapshot()));
  render(<Connected/>);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(screen.getByText('798')).toBeInTheDocument();
  fetcher.mockImplementation(() => new Promise(() => {}));
  await act(async () => { await vi.advanceTimersByTimeAsync(30_001); });
  expect(screen.queryByText('798')).not.toBeInTheDocument();
  // Dashboard + auto-loaded chart bars + one poll = 3, no overlap.
  expect(fetcher).toHaveBeenCalledTimes(3);
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  expect(fetcher).toHaveBeenCalledTimes(3);
});

it('rejects stored stale peer metrics as current and displays recent receipt counters', async () => {
  const metrics = { captured_ms: Date.now(), report: {
    schema: 'osiris.peer-metrics.v1', scope: 'local-node-process', latency_kind: 'verified_receipt_admission_ack',
    peers: [{ peer_id: 'fixture-peer', connected: true, cryptographically_verified_receipts: 7, unconfirmed_timeouts: 2, disconnects: 1 }],
  }};
  fetcher.mockResolvedValue(response({ ...snapshot(), peer_metrics: metrics }));
  const view = render(<Connected/>);
  const table = await screen.findByRole('table', { name: 'Recorded local peer metrics' });
  expect(within(table).getByText('fixture-peer')).toBeInTheDocument();
  expect(within(table).getByText('7')).toBeInTheDocument();
  view.unmount();
  fetcher.mockResolvedValue(response({ ...snapshot(), peer_metrics: { ...metrics, captured_ms: Date.now() - 60_001 } }));
  render(<Connected/>);
  await screen.findByRole('region', { name: 'Network telemetry' });
  expect(screen.queryByText('fixture-peer')).not.toBeInTheDocument();
  expect(screen.getByText(/Recent per-peer telemetry unavailable/)).toBeInTheDocument();
});

it.each([
  ['Options Chain', 'Options chain source', /unavailable until a snapshot is loaded/],
  ['Market Regime', 'Market regime evidence', /Market regime unavailable/],
  ['News & Sentiment', 'News & sentiment sources', /unavailable until a snapshot is loaded/],
] as const)('opens the %s view with truthful missing-source state', async (page, region, message) => {
  fetcher.mockResolvedValue(response(snapshot()));
  render(<Connected page={page}/>);
  const section = await screen.findByRole('region', { name: region });
  expect(within(section).getByText(message)).toBeInTheDocument();
  expect(screen.queryByRole('region', { name: 'Canonical paper account' })).not.toBeInTheDocument();
});

it('rejects a viewer payload that claims research access or carries balances while denied', async () => {
  // Defense in depth: role/research_access disagreement must fail
  // closed so canonical balances can never render for a viewer.
  expect(() => parseDashboard({ ...snapshot(), role: 'viewer' })).toThrow();
  expect(() => parseDashboard({
    ...snapshot(), role: 'viewer', research_access: 'denied',
    paper: null, risk: null, pipeline: null,
    portfolio: { state: 'ready', realized_pnl: '12345' },
  })).toThrow();
  expect(() => parseDashboard({ ...snapshot(), role: 'superuser' })).toThrow();
  fetcher.mockResolvedValue(response({ ...snapshot(), role: 'viewer' }));
  render(<Connected/>);
  expect(await screen.findByRole('alert')).toHaveTextContent('Invalid or expired');
  expect(screen.queryByText('798')).not.toBeInTheDocument();
});

it('renders viewer health while withholding all research views and market requests', async () => {
  const data = { ...snapshot(), role: 'viewer', research_access: 'denied', paper: null, risk: null, pipeline: null, keyless_archive: null };
  fetcher.mockResolvedValue(response(data)); render(<Connected/>);
  await screen.findByRole('region', { name: 'Network telemetry' });
  expect(screen.getAllByText('Access denied for this role.')).toHaveLength(5);
  expect(screen.queryByRole('button', { name: 'Load price history' })).not.toBeInTheDocument();
});

function marketResponse(url: string) {
  const params = new URL(url, 'https://local.invalid').searchParams;
  return { provider: params.get('provider'), symbol: params.get('symbol'), mode: 'synthetic',
    entitlement: 'offline_fixture', live_execution: false, window_start: params.get('start'), window_end: params.get('end'), bars_returned: 1,
    bars: [{ symbol: params.get('symbol'), event_time: params.get('start'), available_at: params.get('start'), open: 100, high: 102, low: 99, close: 101, volume: 4 }] };
}
it('loads actual backend bars, identifies synthetic fixtures and clears history when symbol changes', async () => {
  fetcher.mockImplementation((url: string) => Promise.resolve(response(url.includes('/market/bars?') ? marketResponse(url) : snapshot())));
  render(<Connected/>);
  // Overview chart auto-loads real backend bars on mount.
  await screen.findByRole('img', { name: 'BTC-USD recorded candles' });
  expect(screen.getAllByText(/coinbase-public · synthetic/).length).toBeGreaterThan(0);
  expect(document.querySelector('.chart-price')?.textContent).toContain('101');
  fireEvent.change(screen.getByLabelText('Symbol'), { target: { value: 'ETH-USD' } });
  // Previous symbol history clears, then the new symbol auto-loads.
  expect(screen.queryByRole('img', { name: 'BTC-USD recorded candles' })).not.toBeInTheDocument();
  await screen.findByRole('img', { name: 'ETH-USD recorded candles' });
});

it('rejects invalid snapshot and bar data, duplicate times, mismatched symbol and future availability', () => {
  expect(() => parseDashboard({ ...snapshot(), live_trading_authorized: true })).toThrow();
  expect(() => parseDashboard({ ...snapshot(), generated_at: '2020-01-01T00:00:00Z' })).toThrow();
  expect(() => parseDashboard({ ...snapshot(), paper: undefined })).toThrow();
  const start = new Date(Date.now() - 3600_000).toISOString(), end = new Date().toISOString();
  const data = marketResponse(`/market/bars?provider=fixture&symbol=BTC-USD&start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`);
  for (const invalid of [
    { ...data, symbol: 'OTHER' }, { ...data, live_execution: true },
    { ...data, bars_returned: 2, bars: [...data.bars, ...data.bars] },
    { ...data, bars: [{ ...data.bars[0], close: NaN }] },
    { ...data, bars: [{ ...data.bars[0], high: 1 }] },
    { ...data, bars: [{ ...data.bars[0], available_at: '2100-01-01T00:00:00Z' }] },
  ]) expect(() => parseBars(invalid, 'fixture', 'BTC-USD', start, end)).toThrow();
});

const observed = new Date(Date.now() - 60_000).toISOString();
const eventTime = new Date(Date.now() - 120_000).toISOString();
function provenance(overrides: Record<string, unknown> = {}) {
  return {
    observed_at: observed, event_time: eventTime, source_mode: 'public', source: 'coinbase',
    price: '101', execution_price: '101.2', fill_assumption: 'closed_candle_close_no_slippage',
    max_age_seconds: 300, ...overrides,
  };
}

it('labels recorded signal provenance and withholds model scores and embedded bars', async () => {
  const base = snapshot();
  fetcher.mockResolvedValue(response({
    ...base,
    pipeline: {
      ...base.pipeline,
      strategy: { id: 'momentum-v1', type: 'momentum', side: 'BUY', confidence: '82%', expected_return: '0.42' },
      provenance: { ...provenance(), bars: [{ close: 424242 }], confidence: 0.82 },
    },
  }));
  render(<Connected page="AI Signals"/>);
  const panel = await screen.findByRole('region', { name: 'Recorded research signal' });
  expect(within(panel).getByText(/Observation provenance: coinbase · public/)).toBeInTheDocument();
  expect(within(panel).getByText(/Recorded candle close: 101/)).toBeInTheDocument();
  expect(within(panel).getByText(/Assumed paper fill: 101.2/)).toBeInTheDocument();
  expect(within(panel).getByText(/Validated AI score unavailable/)).toBeInTheDocument();
  expect(within(panel).queryByText('82%')).not.toBeInTheDocument();
  expect(within(panel).queryByText('0.42')).not.toBeInTheDocument();
  expect(within(panel).queryByText('0.82')).not.toBeInTheDocument();
  expect(within(panel).queryByText('424242')).not.toBeInTheDocument();
  expect(screen.queryByRole('region', { name: 'Canonical paper account' })).not.toBeInTheDocument();
});

it('shows an unavailable signal state instead of a zero score when provenance is missing', async () => {
  fetcher.mockResolvedValue(response(snapshot()));
  render(<Connected page="AI Signals"/>);
  const panel = await screen.findByRole('region', { name: 'Recorded research signal' });
  expect(within(panel).getByText(/Signal observation provenance unavailable/)).toBeInTheDocument();
  expect(within(panel).getByText(/Validated AI score unavailable/)).toBeInTheDocument();
  expect(within(panel).queryByText('0.000')).not.toBeInTheDocument();
  expect(within(panel).queryByText(/^0$/)).not.toBeInTheDocument();
});

it('renders reconciled symbol attribution and withholds an unreconciled book', async () => {
  const portfolio = {
    state: 'ready', reconciled_to_account: true, live_execution: false, strategy_attributed: false,
    slippage_attributed: false, source: 'paper_book', as_of: new Date().toISOString(),
    realized_pnl: '0', fees: '2', unrealized_pnl: '18', price_movement: '20',
    strategy_pnl: '999999',
    symbols: [{ symbol: 'BTC-USD', realized_pnl: '0', fees: '2', unrealized_pnl: '18', price_movement: '20', strategy_pnl: '999999' }],
  };
  fetcher.mockResolvedValue(response({ ...snapshot(), portfolio }));
  const view = render(<Connected page="Paper Trading"/>);
  const panel = await screen.findByRole('region', { name: 'Paper portfolio attribution' });
  expect(within(panel).getByText('BTC-USD')).toBeInTheDocument();
  expect(within(panel).getAllByText('20')).toHaveLength(2);
  expect(within(panel).getByText(/Strategy tags: not applied/)).toBeInTheDocument();
  expect(within(panel).queryByText('999999')).not.toBeInTheDocument();
  view.unmount();
  fetcher.mockResolvedValue(response({ ...snapshot(), portfolio: { ...portfolio, state: 'incomplete', reconciled_to_account: false, price_movement: '999999', symbols: portfolio.symbols } }));
  render(<Connected page="Paper Trading"/>);
  const withheld = await screen.findByRole('region', { name: 'Paper portfolio attribution' });
  expect(within(withheld).getByText(/Portfolio attribution unavailable/)).toBeInTheDocument();
  expect(within(withheld).queryByText('999999')).not.toBeInTheDocument();
  expect(within(withheld).queryByText('BTC-USD')).not.toBeInTheDocument();
});

it('rejects signal provenance that is live, future, mis-ordered, or non-decimal', () => {
  const base = { ...snapshot().pipeline, provenance: provenance() };
  expect(parseSignalProvenance(base)?.price).toBe('101');
  expect(parseSignalProvenance({ ...base, provenance: provenance({ live_execution: true }) })).toBeNull();
  expect(parseSignalProvenance({ ...base, provenance: provenance({ observed_at: '2100-01-01T00:00:00Z' }) })).toBeNull();
  expect(parseSignalProvenance({ ...base, provenance: provenance({ event_time: new Date(Date.now() + 1000).toISOString() }) })).toBeNull();
  expect(parseSignalProvenance({ ...base, provenance: provenance({ price: 101 }) })).toBeNull();
  expect(parseSignalProvenance({ ...base, provenance: provenance({ price: 'NaN' }) })).toBeNull();
  expect(parseSignalProvenance({ ...base, provenance: provenance({ max_age_seconds: -1 }) })).toBeNull();
  expect(parseSignalProvenance({ ...base, provenance: { source: 'stored-observation', event_time: eventTime } })?.source).toBe('stored-observation');
  expect(parseSignalProvenance({ ...base, provenance: {} })).toBeNull();
});

it('hides the current snapshot when a malformed response follows a successful refresh', async () => {
  let dashboardCalls = 0;
  fetcher.mockImplementation((url: string) => Promise.resolve(response(
    url.includes('/market/bars?') ? marketResponse(url)
      : ++dashboardCalls === 1 ? snapshot() : { role: 'analyst' })));
  render(<Connected/>); await screen.findByText('798');
  fireEvent.click(screen.getByRole('button', { name: 'Refresh dashboard' }));
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Invalid or expired'));
  expect(screen.queryByText('798')).not.toBeInTheDocument();
});

it('unknown paper cash renders ?? placeholder, never a fabricated zero', async () => {
  const data = snapshot();
  (data.paper as Record<string, unknown>).cash = 'not-money';
  fetcher.mockResolvedValue(response(data));
  render(<Connected/>);
  const account = await screen.findByRole('region', { name: 'Canonical paper account' });
  expect(within(account).getByText('Paper cash').parentElement).toHaveTextContent('??');
  expect(within(account).queryByText('not-money')).not.toBeInTheDocument();
  expect(within(account).queryByText('0.00')).not.toBeInTheDocument();
});

it('withholds the sentiment panel and its request from a viewer', async () => {
  const data = { ...snapshot(), role: 'viewer', research_access: 'denied', paper: null, risk: null, pipeline: null, keyless_archive: null };
  fetcher.mockResolvedValue(response(data));
  render(<Connected page="News & Sentiment"/>);
  expect(await screen.findByText('Access denied for this role.')).toBeInTheDocument();
  expect(screen.queryByRole('region', { name: 'Research intelligence' })).not.toBeInTheDocument();
  expect(screen.queryByRole('region', { name: 'News & sentiment sources' })).not.toBeInTheDocument();
  expect(fetcher.mock.calls.map(call => String(call[0]))).toEqual(['/api/control-plane/dashboard']);
});

it('rejects provider entries that are not paper-safe provider-backed data', () => {
  const base = snapshot();
  for (const providers of [
    [{ provider: 'live-feed', mode: 'live', available: true, supported_asset_classes: ['crypto'] }],
    [{ provider: '', mode: 'public', available: true, supported_asset_classes: ['crypto'] }],
    [{ provider: 'coinbase-public', mode: 'public', available: true, supported_asset_classes: [] }],
    [
      { provider: 'coinbase-public', mode: 'public', available: true, supported_asset_classes: ['crypto'] },
      { provider: 'coinbase-public', mode: 'synthetic', available: true, supported_asset_classes: ['crypto'] },
    ],
    [{ provider: 'coinbase-public', mode: 'public', available: true, supported_asset_classes: ['crypto', 'crypto'] }],
  ]) expect(() => parseDashboard({ ...base, providers })).toThrow();
});

it('renders the keyless archive with honest labels and withholds usable closes while stale', async () => {
  fetcher.mockResolvedValue(response(snapshot()));
  render(<Connected/>);
  const panel = await screen.findByRole('region', { name: 'Keyless archive (local, unlicensed)' });
  expect(within(panel).getByText('No (licensed=false)')).toBeInTheDocument();
  expect(within(panel).getByText('Not authorized')).toBeInTheDocument();
  expect(within(panel).getByText(/Signals/)).toBeInTheDocument();
  expect(within(panel).getByText(/Withheld \(stale, missing or unverified\)/)).toBeInTheDocument();
  expect(within(panel).getByText('coinbase-public')).toBeInTheDocument();
  expect(within(panel).getByText('Stale / missing')).toBeInTheDocument();
  // Even the fresh series close stays withheld until every series is fresh.
  expect(within(panel).queryByText('100.5')).not.toBeInTheDocument();
  expect(within(panel).getAllByText('Withheld')).toHaveLength(2);
  expect(within(panel).getByText(/never relayed to peers/)).toBeInTheDocument();
  const network = screen.getByRole('region', { name: 'Network telemetry' });
  expect(within(network).getByText('Not authorized (paper-only)')).toBeInTheDocument();
  expect(within(network).getByText('Backend projection')).toBeInTheDocument();
});

it('shows a usable close only for a fresh, verified, signal-allowed archive', async () => {
  const data = snapshot();
  Object.assign(data.keyless_archive, {
    freshness_status: 'fresh', fresh: true, signals_allowed: true, stale_series: [],
    series: [{ provider: 'coinbase-public', symbol: 'BTC-USD', bars: 2,
      latest_event_time: new Date().toISOString(), latest_close: 100.5,
      usable_close: 100.5, fresh: true, stale: false, reason: 'fresh' }],
  });
  fetcher.mockResolvedValue(response(data));
  render(<Connected/>);
  const panel = await screen.findByRole('region', { name: 'Keyless archive (local, unlicensed)' });
  expect(within(panel).getByText('100.5')).toBeInTheDocument();
  expect(within(panel).getByText(/Allowed \(fresh keyless data\)/)).toBeInTheDocument();
  expect(within(panel).getByText('No (licensed=false)')).toBeInTheDocument();
});

it('rejects keyless or network payloads that claim licensing, relay, signals or live trading', () => {
  const base = snapshot();
  for (const patch of [
    { licensed: true }, { relay_to_peers_authorized: true },
    { live_trading_authorized: true }, { redistribution_authorized: true },
    { signals_allowed: true }, // stale archive claiming signal use
    { fresh: true, freshness_status: 'fresh', signals_allowed: true, chain_verified: false, stale_series: [] },
    { records: 0 }, // available=true with no records
  ]) expect(() => parseDashboard({
    ...base, keyless_archive: { ...base.keyless_archive, ...patch },
  })).toThrow();
  // Viewer/denied payloads must not carry the research archive at all.
  expect(() => parseDashboard({
    ...base, role: 'viewer', research_access: 'denied',
    paper: null, risk: null, pipeline: null,
  })).toThrow();
  for (const network of [
    { ...base.network, live_trading_authorized: true },
    { ...base.network, schema: 'osiris.something-else.v9' },
  ]) expect(() => parseDashboard({ ...base, network })).toThrow();
  // Older backends without the archive still parse; panel shows unavailable.
  const { keyless_archive: _dropped, ...older } = base;
  expect(parseDashboard(older).keyless_archive).toBeUndefined();
});

it('distinguishes unavailable paper positions from an empty paper book', async () => {
  const missing = snapshot();
  (missing.paper as Record<string, unknown>).positions = null;
  fetcher.mockResolvedValue(response(missing));
  const view = render(<Connected/>);
  const account = await screen.findByRole('region', { name: 'Canonical paper account' });
  expect(within(account).getByText(/Paper positions unavailable/)).toBeInTheDocument();
  expect(within(account).queryByText('No paper positions recorded.')).not.toBeInTheDocument();
  view.unmount();
  const empty = snapshot();
  empty.paper.positions = [];
  fetcher.mockResolvedValue(response(empty));
  render(<Connected/>);
  const emptyAccount = await screen.findByRole('region', { name: 'Canonical paper account' });
  expect(within(emptyAccount).getByText('No paper positions recorded.')).toBeInTheDocument();
  expect(within(emptyAccount).getByText(/Open paper positions:/)).toHaveTextContent('0');
});

it('mounts the paper pipeline panel only on the Paper Trading page', async () => {
  fetcher.mockResolvedValue(response(snapshot()));
  const view = render(<Connected page="Paper Trading"/>);
  expect(await screen.findByRole('region', { name: 'Paper pipeline' })).toBeInTheDocument();
  view.unmount();
  render(<Connected page="Dashboard"/>);
  await screen.findByRole('region', { name: 'Canonical paper account' });
  expect(screen.queryByRole('region', { name: 'Paper pipeline' })).not.toBeInTheDocument();
});
