import { render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import {
  ControlPlaneStatusPanel, ExperimentsPanel, IncidentsPanel, JobsPanel,
  KeylessFreshnessPanel, parseControlPlaneStatus, parseExperiments,
  parseIncidentStatus, parseJobs, parseKeylessFreshness,
} from '../OpsPanels';

const ok = (data: unknown, status = 200) => ({ ok: status === 200, status, json: async () => data });
const fetcher = vi.fn();
beforeEach(() => { fetcher.mockReset(); vi.stubGlobal('fetch', fetcher); });

const status = {
  configured: true, role: 'analyst', storage: 'single-authority-sqlite',
  live_execution: false, independent_host_acceptance: false, recent_job_count: 3,
};
const incidents = {
  open_incidents: [], kill_switch_latched: false, quarantined_peers: [],
  clock_decisions: [], live_trading_authorized: false,
  paper_kill_switch_released: false,
};
const freshness = {
  schema: 'osiris.keyless-freshness.v1', status: 'stale', fresh: false,
  signals_allowed: false, records: 8, stale_series: ['kraken-public:ETH-USD'],
  series: [], evaluated_at: '2026-12-23T00:00:00+00:00', licensed: false,
  redistribution_authorized: false, relay_to_peers_authorized: false,
  live_trading_authorized: false, live_execution: false,
};

it('renders control-plane status from the auth-gated route', async () => {
  fetcher.mockResolvedValue(ok(status));
  render(<ControlPlaneStatusPanel authorization="token-1"/>);
  expect(await screen.findByText('single-authority-sqlite')).toBeInTheDocument();
  expect(screen.getByText('Not verified')).toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledWith('/api/control-plane/status',
    expect.objectContaining({ headers: { Authorization: 'Bearer token-1' } }));
});

it('valid empty incidents/jobs/experiments are empty, not unavailable', async () => {
  fetcher.mockImplementation(async (url: string) =>
    ok(url.endsWith('/jobs') ? { jobs: [] }
      : url.includes('/experiments') ? { experiments: [] } : incidents));
  render(<><IncidentsPanel authorization="t"/><JobsPanel authorization="t"/>
    <ExperimentsPanel authorization="t"/></>);
  expect(await screen.findByText('No open incidents recorded.')).toBeInTheDocument();
  expect(await screen.findByText('No research jobs recorded.')).toBeInTheDocument();
  expect(await screen.findByText('No experiments recorded.')).toBeInTheDocument();
});

it('renders jobs, experiments and stale keyless freshness honestly', async () => {
  fetcher.mockImplementation(async (url: string) => ok(
    url.endsWith('/jobs')
      ? { jobs: [{ id: 'job-1', kind: 'backtest', status: 'queued', attempts: 0, result: null }] }
      : url.includes('/experiments')
        ? { experiments: [{ experiment_id: 'exp-1', status: 'completed',
            created_at: '2026-12-23T00:00:00+00:00', live_execution: false,
            deployment_authorized: false }] }
        : freshness));
  render(<><JobsPanel authorization="t"/><ExperimentsPanel authorization="t"/>
    <KeylessFreshnessPanel authorization="t"/></>);
  expect(await screen.findByText('job-1')).toBeInTheDocument();
  expect(await screen.findByText('exp-1')).toBeInTheDocument();
  expect(await screen.findByText(/Stale or missing series: kraken-public:ETH-USD/)).toBeInTheDocument();
  expect(screen.getByText('Withheld')).toBeInTheDocument();
  expect(screen.getByText('No (licensed=false)')).toBeInTheDocument();
});

it('backend failure is unavailable, never an empty state', async () => {
  fetcher.mockResolvedValue(ok({}, 503));
  render(<><JobsPanel authorization="t"/><IncidentsPanel authorization="t"/></>);
  expect(await screen.findByText(/Research jobs unavailable\. An empty queue is not assumed\./))
    .toBeInTheDocument();
  expect(await screen.findByText(/Incident status unavailable\. An all-clear is not assumed\./))
    .toBeInTheDocument();
  expect(screen.queryByText('No research jobs recorded.')).not.toBeInTheDocument();
});

it('shows access denied for a role without research-read', async () => {
  fetcher.mockResolvedValue(ok({}, 403));
  render(<ExperimentsPanel authorization="t"/>);
  expect(await screen.findByText('Access denied for this role.')).toBeInTheDocument();
});

it('does not fetch without authorization', () => {
  render(<JobsPanel authorization=""/>);
  expect(fetcher).not.toHaveBeenCalled();
});

it('parsers reject live-trading claims and inconsistent payloads', () => {
  expect(parseControlPlaneStatus({ ...status, live_execution: true })).toBeNull();
  expect(parseControlPlaneStatus({ ...status, role: 'root' })).toBeNull();
  expect(parseIncidentStatus({ ...incidents, live_trading_authorized: true })).toBeNull();
  expect(parseIncidentStatus({ ...incidents, open_incidents: [{ bad: 1 }] })).toBeNull();
  expect(parseJobs({ jobs: 'none' })).toBeNull();
  expect(parseJobs({})).toBeNull();
  expect(parseExperiments({ experiments: [{ experiment_id: 'e', status: 'done',
    created_at: 'x', live_execution: false, deployment_authorized: true }] })).toBeNull();
  expect(parseKeylessFreshness({ ...freshness, licensed: true })).toBeNull();
  expect(parseKeylessFreshness({ ...freshness, signals_allowed: true })).toBeNull();
  expect(parseKeylessFreshness(freshness)?.status).toBe('stale');
});
