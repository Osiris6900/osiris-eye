import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { IncidentsPanel, JobsPanel, parseKeylessFreshness } from '../OpsPanels';
import { readApi } from '../dashboardData';
import { MAX_BARS_JSON_BYTES } from '../boundedJson';
import { SourceViews } from '../SourceViews';
import MarketMechanics from '../MarketMechanics';

const ok = (data: unknown) => ({ ok: true, status: 200, json: async () => data });
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it('incidents: peer identities are count-only and the incident list is bounded', async () => {
  const incidents = Array.from({ length: 50 }, (_, i) => ({
    incident_id: `inc-${i}`, severity: 'high', source: 'watchdog',
    summary: `summary-${i}`, kill_latched: false,
  }));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok({
    open_incidents: incidents, kill_switch_latched: false,
    quarantined_peers: ['peer-identity-secret-1', 'peer-identity-secret-2'],
    clock_decisions: [], live_trading_authorized: false,
    paper_kill_switch_released: false,
  })));
  render(<IncidentsPanel authorization="Bearer fixture-token" />);
  expect(await screen.findByText(/summary-0/)).toBeInTheDocument();
  expect(screen.queryByText(/peer-identity-secret/)).not.toBeInTheDocument();
  expect(screen.queryAllByText(/summary-\d+/).length).toBeLessThanOrEqual(20);
  expect(screen.getByText(/more .*not shown/i)).toBeInTheDocument();
});

const freshness = (over: Record<string, unknown>) => ({
  schema: 'osiris.keyless-freshness.v1', status: 'fresh', fresh: true,
  signals_allowed: true, records: 8, stale_series: [],
  series: [{ provider: 'kraken-public', symbol: 'ETH-USD', fresh: true, stale: false }],
  evaluated_at: new Date().toISOString(), licensed: false,
  redistribution_authorized: false, relay_to_peers_authorized: false,
  live_trading_authorized: false, live_execution: false, ...over,
});

it('keyless freshness: an old evaluation cannot claim fresh/signals allowed', () => {
  expect(parseKeylessFreshness(freshness({}))).not.toBeNull();
  expect(parseKeylessFreshness(freshness({
    evaluated_at: new Date(Date.now() - 3600_000).toISOString(),
  }))).toBeNull();
  // Fresh with no backing series rows is an unsupported claim.
  expect(parseKeylessFreshness(freshness({ series: [] }))).toBeNull();
  expect(parseKeylessFreshness(freshness({
    series: [{ provider: 'kraken-public', symbol: 'ETH-USD', fresh: false, stale: true }],
  }))).toBeNull();
});

it('ops panels: a hung poll times out to unavailable instead of hanging forever', async () => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', vi.fn().mockImplementation(() => new Promise(() => {})));
  render(<JobsPanel authorization="Bearer fixture-token" />);
  await act(async () => { await vi.advanceTimersByTimeAsync(13_000); });
  expect(screen.getByText(/Research jobs unavailable/)).toBeInTheDocument();
});

it('ops panels: a late older poll cannot overwrite a newer result', async () => {
  vi.useFakeTimers();
  const resolvers: ((value: unknown) => void)[] = [];
  vi.stubGlobal('fetch', vi.fn().mockImplementation(
    () => new Promise(resolve => { resolvers.push(resolve); })));
  render(<JobsPanel authorization="Bearer fixture-token" />);
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  expect(resolvers.length).toBeGreaterThanOrEqual(2);
  const job = (id: string) => ok({ jobs: [{ id, kind: 'backtest', status: 'queued', attempts: 0 }] });
  await act(async () => { resolvers[resolvers.length - 1](job('job-new')); });
  expect(screen.getByText('job-new')).toBeInTheDocument();
  await act(async () => { resolvers[0](job('job-old')); });
  expect(screen.getByText('job-new')).toBeInTheDocument();
  expect(screen.queryByText('job-old')).not.toBeInTheDocument();
});

it('readApi: summary routes use the small body cap, bars opt into the large cap', async () => {
  const big = JSON.stringify({ pad: 'x'.repeat(3_000_000) });
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: true, status: 200, headers: { get: () => null },
    text: async () => big,
  }));
  const signal = new AbortController().signal;
  await expect(readApi('/status', 'Bearer fixture-token', signal)).rejects.toThrow(/exceeded/);
  await expect(readApi('/market/bars', 'Bearer fixture-token', signal, MAX_BARS_JSON_BYTES))
    .resolves.toMatchObject({ pad: expect.any(String) });
});

function optionsBody(contracts: unknown[], records = 1) {
  return {
    kind: 'options', entity: 'NIFTY', status: 'available',
    as_of: new Date().toISOString(), live_execution: false,
    records: Array.from({ length: records }, (_, r) => ({
      id: `fixture-${r}`, kind: 'options', entity: 'NIFTY', source: 'offline-fixture',
      source_mode: 'synthetic', live_execution: false,
      event_time: new Date(Date.now() - 1000).toISOString(),
      available_at: new Date().toISOString(), rights_reference: 'offline-only',
      record_sha256: 'a'.repeat(64),
      payload: { underlying: 'NIFTY', expiry: '2026-11-19', currency: 'INR', contracts },
    })),
  };
}
const contract = (over: Record<string, unknown> = {}) => ({
  symbol: 'FIXTURE-CALL', option_type: 'CALL', strike: '24000',
  bid: '100', ask: '101', volume: 10, open_interest: 50, ...over,
});

it.each([
  ['crossed quote', contract({ bid: '102', ask: '101' })],
  ['negative strike', contract({ strike: '-24000' })],
  ['negative bid', contract({ bid: '-1' })],
  ['negative volume', contract({ volume: -1 })],
])('source views: %s rejects the snapshot whole', async (_name, bad) => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(optionsBody([bad]))));
  render(<SourceViews kind="options" authorization="Session fixture-token" />);
  fireEvent.click(screen.getByRole('button', { name: 'Load option snapshots' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Invalid source snapshot');
  expect(screen.queryByText('FIXTURE-CALL')).not.toBeInTheDocument();
});

it('source views: rendered contract rows are bounded across records', async () => {
  const contracts = Array.from({ length: 100 }, (_, i) =>
    contract({ symbol: `CONTRACT-${i}` }));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(optionsBody(contracts, 5))));
  const { container } = render(
    <SourceViews kind="options" authorization="Session fixture-token" />);
  fireEvent.click(screen.getByRole('button', { name: 'Load option snapshots' }));
  await screen.findAllByText('CONTRACT-0');
  expect(container.querySelectorAll('tbody tr').length).toBeLessThanOrEqual(100);
});

const mechanicsModule = {
  id: 'gex', name: 'Dealer GEX', endpoint: '/research/market-mechanics/dealer-gex',
  evidence_strength: 'mechanical', mechanism: 'Signed dealer exposure',
  limitations: ['Synthetic input'], sample_input: { positions: [] },
};

it.each([
  ['live claim', { research_only: true, execution_enabled: false, live_trading_authorized: true }],
  ['missing research-only label', { exposure: 123 }],
  ['execution enabled', { research_only: true, execution_enabled: true }],
])('market mechanics: result with %s is withheld, not rendered', async (_name, result) => {
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(ok({ modules: [mechanicsModule] }))
    .mockResolvedValueOnce(ok(result)));
  render(<MarketMechanics />);
  fireEvent.click(await screen.findByRole('button', { name: 'Run diagnostic' }));
  expect(await screen.findByRole('alert')).toHaveTextContent(/invalid|unavailable/i);
  expect(screen.queryByLabelText('Diagnostic result JSON')).not.toBeInTheDocument();
});
