import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { authorizationHeader, textValue } from '../dashboardData';
import { scrubForDisplay } from '../AdminCentre';
import { LiveTradingSetup, LIVE_SETUP_STORAGE_KEY } from '../LiveTradingSetup';
import { SourceViews } from '../SourceViews';
import { ResearchWorkspace } from '../ResearchWorkspace';
import { parseExperiments, parseIncidentStatus, parseJobs, parseKeylessFreshness } from '../OpsPanels';

const ok = (data: unknown) => ({ ok: true, status: 200, json: async () => data });
beforeEach(() => { vi.restoreAllMocks(); localStorage.clear(); });

it('authorizationHeader caps scheme-prefixed credentials too (#414 IAM)', () => {
  expect(authorizationHeader('Bearer abc')).toBe('Bearer abc');
  for (const bad of [`Bearer ${'x'.repeat(5000)}`, `Session ${'x'.repeat(5000)}`,
    'Bearer abc\u0000def', 'Bearer abcédef', 'abcédef']) {
    expect(() => authorizationHeader(bad)).toThrow('Invalid authorization.');
  }
});

it('textValue refuses unbounded display strings (#409 dashboard)', () => {
  expect(textValue('headline')).toBe('headline');
  expect(textValue('x'.repeat(2001))).toBe('Unavailable');
  expect(textValue('x'.repeat(5000), 'Missing')).toBe('Missing');
});

it('scrubForDisplay bounds array and key fan-out (#413 observability)', () => {
  const scrubbed = scrubForDisplay({
    rows: Array.from({ length: 5000 }, (_, i) => i),
    wide: Object.fromEntries(Array.from({ length: 5000 }, (_, i) => [`k${i}`, i])),
  }) as { rows: unknown[]; wide: Record<string, unknown> };
  expect(scrubbed.rows).toBeNull(); // over-cap: unavailable, not truncated
  expect(Object.keys(scrubbed.wide).length).toBeLessThanOrEqual(1000);
});

it('live setup draft refuses oversized stored JSON before parsing it as a draft', () => {
  localStorage.setItem(LIVE_SETUP_STORAGE_KEY, `{"pad":"${'x'.repeat(100_000)}"}`);
  render(<LiveTradingSetup />);
  expect(screen.getByRole('alert')).toHaveTextContent('Saved setup could not be loaded');
  expect(screen.getByLabelText(/Broker/)).toHaveValue('');
});

it('live setup draft rejects control characters in persisted fields', async () => {
  render(<LiveTradingSetup />);
  fireEvent.change(screen.getByLabelText(/Broker/), { target: { value: 'broker\u0007name' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save setup draft' }));
  expect(await screen.findByRole('alert')).toBeInTheDocument();
  expect(localStorage.getItem(LIVE_SETUP_STORAGE_KEY)).toBeNull();
});

function newsRecord(patch: Record<string, unknown> = {}) {
  const now = new Date().toISOString();
  return { kind: 'news', entity: 'GLOBAL', status: 'available', as_of: now, live_execution: false,
    records: [{ id: 'r1', kind: 'news', entity: 'GLOBAL', source: 'offline-fixture',
      source_mode: 'synthetic', live_execution: false,
      event_time: new Date(Date.now() - 1000).toISOString(), available_at: now,
      rights_reference: 'offline-only', record_sha256: 'a'.repeat(64),
      payload: { title: 'Fixture headline', url: 'https://example.invalid/news', sentiment: null },
      ...patch }] };
}

it.each([
  ['timezone-less event_time', { event_time: '2026-12-24T10:00:00' }],
  ['missing record hash', { record_sha256: undefined }],
  ['non-hex record hash', { record_sha256: 'not-a-hash' }],
  ['missing rights reference', { rights_reference: '' }],
  ['unbounded source label', { source: 'x'.repeat(5000) }],
])('source views reject %s instead of rendering partial lineage (#415)', async (_name, patch) => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(newsRecord(patch))));
  render(<SourceViews kind="news" authorization="token-1" />);
  fireEvent.click(screen.getByRole('button', { name: 'Load news snapshots' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Invalid source snapshot');
  expect(screen.queryByText('Fixture headline')).not.toBeInTheDocument();
});

it('source views reject duplicate record ids', async () => {
  const data = newsRecord();
  data.records = [data.records[0], { ...data.records[0] }];
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(data)));
  render(<SourceViews kind="news" authorization="token-1" />);
  fireEvent.click(screen.getByRole('button', { name: 'Load news snapshots' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Invalid source snapshot');
});

it('research reports reject duplicate/unbounded rows and unknown roles (#413)', async () => {
  const reports = { jobs: [{ id: 'j1', kind: 'backtest', status: 'queued' },
      { id: 'j1', kind: 'backtest', status: 'queued' }],
    experiments: [], models: [], shadow_runs: [], role: 'operator' };
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(reports)));
  render(<ResearchWorkspace page="Reports" authorization="token-1" onAuthorization={() => {}} />);
  fireEvent.click(screen.getByRole('button', { name: 'Load reports' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Invalid report response');
});

it('ops parsers reject duplicates, unbounded summaries and bogus instants (#413)', () => {
  const incidents = { open_incidents: [{ incident_id: 'i1', severity: 'high', source: 's',
        summary: 'x'.repeat(5000), kill_latched: false }],
      kill_switch_latched: false, quarantined_peers: ['p1', 'p1'], clock_decisions: [],
      live_trading_authorized: false, paper_kill_switch_released: false };
  expect(parseIncidentStatus(incidents)).toBeNull();
  expect(parseJobs({ jobs: [
    { id: 'j1', kind: 'k', status: 's', attempts: 0 },
    { id: 'j1', kind: 'k', status: 's', attempts: 0 }] })).toBeNull();
  expect(parseExperiments({ experiments: [{ experiment_id: 'e1', status: 'done',
    created_at: '2026-12-23 10:00:00', live_execution: false,
    deployment_authorized: false }] })).toBeNull();
  const freshness = { schema: 'osiris.keyless-freshness.v1', status: 'stale', fresh: false,
    signals_allowed: false, records: 8, stale_series: ['a:b', 'a:b'], series: [42],
    evaluated_at: 'not-a-time', licensed: false, redistribution_authorized: false,
    relay_to_peers_authorized: false, live_trading_authorized: false, live_execution: false };
  expect(parseKeylessFreshness(freshness)).toBeNull();
});
