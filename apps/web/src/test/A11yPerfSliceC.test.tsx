import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { ErrorBoundary } from '../ErrorBoundary';
import { IntelligencePanel } from '../IntelligencePanel';
import { ResearchWorkspace } from '../ResearchWorkspace';
import { SourceViews } from '../SourceViews';

it('error boundary focuses its heading and offers a reload button', () => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  function Boom(): never { throw new Error('boom'); }
  render(<ErrorBoundary><Boom /></ErrorBoundary>);
  expect(screen.getByRole('heading', { name: 'OSIRIS EYE unavailable' })).toHaveFocus();
  expect(screen.getByRole('button', { name: 'Reload page' })).toHaveAttribute('type', 'button');
  expect(screen.getByRole('alert')).toHaveTextContent('Live trading remains disabled');
});

it('intelligence loading state is a polite status region', () => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  render(<IntelligencePanel authorization="fixture-token" />);
  expect(screen.getByRole('status')).toHaveTextContent('Loading research telemetry');
  expect(screen.getByRole('region', { name: 'Research intelligence' })).toHaveAttribute('aria-busy', 'true');
});

it('research reports table has caption and column scopes, bounded rendering', async () => {
  const jobs = Array.from({ length: 105 }, (_, i) => ({ id: `job-${i}`, kind: 'backtest', status: 'done' }));
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, status: 200,
    json: async () => ({ jobs, experiments: [], models: [], shadow_runs: [], role: 'analyst' }) }));
  render(<ResearchWorkspace page="Reports" authorization="" onAuthorization={() => {}} />);
  fireEvent.click(screen.getByRole('button', { name: 'Load reports' }));
  expect(await screen.findByText('Recorded research jobs')).toBeInTheDocument();
  for (const name of ['Job', 'Tool', 'Status'])
    expect(screen.getByRole('columnheader', { name })).toHaveAttribute('scope', 'col');
  expect(screen.getByText(/Showing the first 100 jobs/)).toBeInTheDocument();
  expect(screen.queryByText('job-104')).not.toBeInTheDocument();
});

it('options table headers carry scope and the scroll region is keyboard reachable', async () => {
  const data = { kind: 'options', entity: 'NIFTY', status: 'available', as_of: new Date().toISOString(), live_execution: false,
    records: [{ id: 'fixture', kind: 'options', entity: 'NIFTY', source: 'offline-fixture', source_mode: 'synthetic',
      live_execution: false, event_time: new Date(Date.now() - 1000).toISOString(), available_at: new Date().toISOString(),
      rights_reference: 'offline-only', record_sha256: 'a'.repeat(64),
      payload: { underlying: 'NIFTY', expiry: '2026-11-19', currency: 'INR',
        contracts: [{ symbol: 'FIXTURE-CALL', option_type: 'CALL', strike: '24000', bid: '100', ask: '101', volume: 10, open_interest: 50 }] } }] };
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => data }));
  render(<SourceViews kind="options" authorization="Session fixture-token" />);
  fireEvent.click(screen.getByRole('button', { name: 'Load option snapshots' }));
  await screen.findByText('FIXTURE-CALL');
  expect(screen.getByRole('columnheader', { name: 'Contract' })).toHaveAttribute('scope', 'col');
  expect(screen.getByRole('region', { name: 'Recorded option quotes table' })).toHaveAttribute('tabindex', '0');
});
