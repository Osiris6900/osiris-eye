import { render, screen, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { DashboardWorkspace } from '../DashboardWorkspace';

vi.mock('../LiveCryptoTape', () => ({ default: () => <section aria-label="Live crypto prices"/> }));
vi.mock('../SystemsStatusPanel', () => ({ SystemsStatusPanel: () => <section aria-label="Systems status"/> }));
vi.mock('../PaperPipelinePanel', () => ({ PaperPipelinePanel: () => <section aria-label="Paper pipeline"/> }));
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

const snapshot = (overrides: Record<string, unknown> = {}) => ({
  schema: 'osiris.dashboard.v1', generated_at: new Date().toISOString(), role: 'analyst',
  live_trading_authorized: false, research_access: 'allowed',
  network: { schema: 'osiris.admin_network_status.v1', live_trading_authorized: false,
    ingestion_enabled: false, local_live_node: { status: 'observed', connected_peers: 1 },
    peer_health: { status: 'enrolled_registry', peer_count: 2 } },
  keyless_archive: { schema: 'osiris.keyless-archive-summary.v1', access: 'keyless',
    available: true, chain_verified: true, records: 8, freshness_status: 'fresh',
    fresh: true, signals_allowed: true, stale_series: [], licensed: false, redistribution_authorized: false,
    relay_to_peers_authorized: false, live_trading_authorized: false, live_execution: false, series: [] },
  feeds: { adapter_count: 3, suspended_count: 0, stale_review_count: 0, adapters: [] },
  providers: [{ provider: 'coinbase-public', mode: 'synthetic', available: true, supported_asset_classes: ['crypto'] }],
  paper: { source_ledger: 'canonical_execution', initialized: true, reconciliation: { passed: true },
    cash: '798', pnl: { realized: '5', unrealized: '18', equity: '1018' }, market_value: '220',
    marks_available: true, fill_count: 1, positions: [], recent_fills: [] },
  risk: { flag_count: 0, flags: [], risk_gate: 'enforced', market_value: '220', cost_basis_gross: '202' },
  pipeline: { instrument: '', proposal: 'none' },
  ...overrides,
});
const fetcher = vi.fn();
beforeEach(() => { fetcher.mockReset(); vi.stubGlobal('fetch', fetcher); });

it('overview hero shows only real snapshot values, never photo demo numbers', async () => {
  fetcher.mockResolvedValue({ ok: true, status: 200, json: async () => snapshot() });
  render(<DashboardWorkspace page="Dashboard" authorization="fixture-token" onAuthorization={() => {}}/>);
  const hero = await screen.findByRole('region', { name: 'Network overview' });
  expect(within(hero).getByText('Local connected peers')).toBeInTheDocument();
  expect(within(hero).getAllByText('1018').length).toBeGreaterThanOrEqual(1);
  expect(within(hero).getByText(/Peer location telemetry unavailable/)).toBeInTheDocument();
  expect(within(hero).getAllByText(/Source not connected/)).toHaveLength(3);
  // Photo layout slots exist with honest states; ticker strip is real-source component.
  for (const name of ['Peer map','Paper portfolio summary','Risk overview','P2P activity','P2P order book','Network trust','Top markets summary']) {
    expect(within(hero).getByRole('region', { name })).toBeInTheDocument();
  }
  // Photo-layout slots with honest states: win-rate has no source,
  // trust score is a dash, reset has no endpoint. Map stats are only
  // real-source slots (no Countries/Uptime Unavailable blocks).
  expect(within(hero).getByText('Enrolled peers')).toBeInTheDocument();
  expect(within(hero).queryByText('Countries')).not.toBeInTheDocument();
  expect(within(hero).getByText('Win Rate')).toBeInTheDocument();
  expect(within(hero).getByRole('button', { name: 'Reset Demo Funds' })).toBeDisabled();
  expect(within(hero).getAllByText(/—/)[0]).toBeInTheDocument();
  expect(within(hero).getByRole('region', { name: 'Market chart' })).toBeInTheDocument();
  // Photo layout: region labels on the decorative map, no peer counts;
  // slim connect bar when connected, manual token still reachable.
  for (const region of ['North America', 'Europe', 'Asia', 'Oceania']) {
    expect(within(hero).getByText(region)).toBeInTheDocument();
  }
  expect(within(hero).queryByText(/18,742|21,847|12,483/)).not.toBeInTheDocument();
  // Generated map image asset wired as decoration only: the artwork
  // carries no peer claim and every number is the real snapshot's.
  const map = within(hero).getByRole('region', { name: 'Peer map' });
  const mapImg = map.querySelector('.world-map-art img');
  expect(mapImg).not.toBeNull();
  expect(mapImg?.getAttribute('src')).toContain('worldMap');
  expect(map.querySelectorAll('.world-map-label').length).toBe(7);
  // Same-image round: reference map range labels + portfolio
  // sparkline frame exist, both honestly source-less (no invented
  // curve, no geo claim behind the range labels).
  for (const range of ['24H', '1H', '7D', '30D']) {
    expect(within(map).getByText(range)).toBeInTheDocument();
  }
  expect(within(hero).getByLabelText(/Equity history chart unavailable/)).toBeInTheDocument();
  expect(within(hero).getByText(/Equity history — source not connected/)).toBeInTheDocument();
  expect(screen.getByText(/Connected · Role: analyst/)).toBeInTheDocument();
  expect(screen.getByText('Manual token')).toBeInTheDocument();
  expect(screen.getByLabelText('Dashboard authorization')).toBeInTheDocument();
  for (const fake of ['68,291', '128', '$102,847.32', '98.7', '97,842.16', '1.24M']) {
    expect(within(hero).queryByText(fake)).not.toBeInTheDocument();
  }
});

it('overview hero withholds equity and peers when data is unverified', async () => {
  fetcher.mockResolvedValue({ ok: true, status: 200, json: async () => snapshot({
    network: { schema: 'osiris.admin_network_status.v1', live_trading_authorized: false,
      ingestion_enabled: false, local_live_node: { status: 'unavailable' }, peer_health: { status: 'unavailable' } },
    paper: { source_ledger: 'canonical_execution', initialized: true, reconciliation: { passed: false },
      cash: '798', pnl: { realized: '5', unrealized: '18', equity: '1018' }, marks_available: true,
      fill_count: 1, positions: [], recent_fills: [] },
  }) });
  render(<DashboardWorkspace page="Dashboard" authorization="fixture-token" onAuthorization={() => {}}/>);
  const hero = await screen.findByRole('region', { name: 'Network overview' });
  expect(within(hero).queryByText('1018')).not.toBeInTheDocument();
  expect(within(hero).getByText(/Verified paper equity unavailable/)).toBeInTheDocument();
  // Missing values are small muted dashes, not large Unavailable blocks.
  expect(within(hero).getAllByText('—').length).toBeGreaterThanOrEqual(2);
  expect(within(hero).queryByText('Unavailable')).not.toBeInTheDocument();
});
