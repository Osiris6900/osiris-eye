import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import {
  ApiHealthPanel, AttributionPanel, CommandCentrePanel,
  DedicatedSystemsPanel, DurableStoragePanel, ExecutionTcaPanel,
  MetricsPanel, RecordLookupPanel, parseApiHealth, parseAttribution,
  parseCommandCentre, parseDedicatedStatus, parseDurableStorage,
  parseExecutionTca, parseLookup, parseMetrics,
} from '../RoutePanels';

const ok = (data: unknown, status = 200) => ({
  ok: status === 200, status, json: async () => data,
  text: async () => (typeof data === 'string' ? data : JSON.stringify(data)),
});
const fetcher = vi.fn();
beforeEach(() => { fetcher.mockReset(); vi.stubGlobal('fetch', fetcher); });

const health = {
  status: 'ok', mode: 'research_only', live_execution: false,
  data_store: 'sqlite', module_count: 70,
  clock_health: { status: 'healthy', live_trading_authorized: false },
};
const dedicatedNotRun = {
  ran: false, gate_passed: null, systems: {}, role: 'analyst',
  detail: 'no dedicated-systems gate run recorded in this process',
  live_trading_authorized: false,
};
const durableUnconfigured = {
  durable: false, configured: false, reason: 'durable_storage_not_configured',
  production_like: true, stateful_routes_fail_closed: true,
  live_execution: false, live_trading_authorized: false,
};
const attribution = {
  source: 'canonical-paper-execution-ledger', fill_count: 2,
  realized_pnl: '12.50', missing_reference_fill_count: 1,
  unrealized_pnl_attributed: false, strategy_tagged_fill_count: 1,
  unattributed_fill_count: 1, slippage_coverage_complete: false,
  slippage_is_diagnostic_not_additional_pnl: true,
  fees_already_included_in_ledger_pnl: true,
  live_execution: false, live_trading_authorized: false,
  strategies: {
    sma: { realized_pnl: '12.50', fees: '0.25', slippage: '0.10', fills: 1,
      slippage_fill_count: 1, missing_reference_fill_count: 0 },
    unattributed: { realized_pnl: '0', fees: '0.10', slippage: '0', fills: 1,
      slippage_fill_count: 0, missing_reference_fill_count: 1 },
  },
};
const tca = {
  source: 'canonical-paper-execution-ledger', fill_count: 1,
  analyzed_fill_count: 1, missing_reference_fill_count: 0,
  reference_coverage_complete: true,
  orders: [{ client_order_id: 'ord-1', symbol: 'BTC-USD', side: 'BUY',
    strategy: 'sma', status: 'filled', state: 'filled',
    executed_shortfall: '1.25', executed_shortfall_bps: '12.5',
    fill_count: 1 }],
  totals: { order_count: 1, fill_count: 1, executed_shortfall: '1.25',
    executed_shortfall_bps: '12.5', fees: '0.25' },
  executed_quantity_only: true, unfilled_opportunity_cost_included: false,
  benchmark_market_data_independently_verified: false,
  production_calibrated: false, live_execution: false,
};
const commandCentre = {
  schema: 'osiris.command_centre.v1', overall_status: 'no_known_incidents',
  role: 'operator', trace_id: 'a'.repeat(32),
  incidents: { open: [], open_count: 0, kill_switch_latched: false },
  alerts: { pending: [], pending_count: 0, delivered_count: 2 },
  node_health: { quarantined_peers: [],
    peer_telemetry: { state: 'unknown' },
    independent_host_verified: false },
  recovery: { state: 'no_open_incidents_recorded',
    paper_kill_switch_released: false, rto_seconds: null, rpo_seconds: null,
    independent_host_verified: false, independent_operator_accepted: false },
  traces: { stored_trace_ids: [], stored_count: 0, pending_delivery_count: 0 },
  live_trading_authorized: false, independent_host_verified: false,
};
const metricsText = [
  '# TYPE osiris_requests_total counter',
  '# TYPE osiris_request_duration_ms_sum counter',
  'osiris_requests_total{component="platform",status_class="2xx"} 41',
  'osiris_request_duration_ms_sum{component="platform",status_class="2xx"} 123.5',
  '# TYPE osiris_p2p_peer_count gauge',
  '# local-node-process snapshot; independent_host_provenance_verified=false',
  'osiris_p2p_peer_count 1',
  'osiris_p2p_verified_receipts 7',
  '',
].join('\n');

it('renders API health without sending the dashboard credential', async () => {
  fetcher.mockResolvedValue(ok(health));
  render(<ApiHealthPanel authorization="token-1"/>);
  expect(await screen.findByText('sqlite')).toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledWith('/api/health',
    expect.objectContaining({ headers: {} }));
});

it('renders the degraded health body as degraded, not unavailable', async () => {
  fetcher.mockResolvedValue(ok({ ...health, status: 'degraded',
    data_store: 'unavailable',
    clock_health: { status: 'degraded', live_trading_authorized: false } }, 503));
  render(<ApiHealthPanel authorization="t"/>);
  expect(await screen.findByText(/Backend is degraded/)).toBeInTheDocument();
});

it('not-run dedicated gate and unconfigured storage are honest empty states', async () => {
  fetcher.mockImplementation(async (url: string) =>
    ok(url.includes('dedicated') ? dedicatedNotRun : durableUnconfigured));
  render(<><DedicatedSystemsPanel authorization="t"/>
    <DurableStoragePanel authorization="t"/></>);
  expect(await screen.findByText(/No dedicated-systems gate run recorded/))
    .toBeInTheDocument();
  expect(await screen.findByText(/Durable storage is not configured/))
    .toBeInTheDocument();
  expect(screen.getByText(/Fail closed/)).toBeInTheDocument();
});

it('renders attribution, TCA, command centre and metrics', async () => {
  fetcher.mockImplementation(async (url: string) =>
    url.endsWith('/metrics') ? ok(metricsText)
      : ok(url.endsWith('/attribution') ? attribution
        : url.endsWith('/execution/tca') ? tca : commandCentre));
  render(<><AttributionPanel authorization="t"/><ExecutionTcaPanel authorization="t"/>
    <CommandCentrePanel authorization="t"/><MetricsPanel authorization="t"/></>);
  expect((await screen.findAllByText('sma')).length).toBeGreaterThan(0);
  expect(await screen.findByText('ord-1')).toBeInTheDocument();
  expect(await screen.findByText(/No open incidents or pending alerts recorded/))
    .toBeInTheDocument();
  expect(await screen.findByText('41')).toBeInTheDocument();
  expect(screen.getByText('verified receipts')).toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledWith('/api/control-plane/attribution',
    expect.objectContaining({ headers: { Authorization: 'Bearer t' } }));
});

it('backend failure is unavailable, never an empty state', async () => {
  fetcher.mockResolvedValue(ok({}, 503));
  render(<><AttributionPanel authorization="t"/><MetricsPanel authorization="t"/></>);
  expect(await screen.findByText(/Strategy attribution unavailable/))
    .toBeInTheDocument();
  expect(await screen.findByText(/Request metrics unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/No paper fills recorded/)).not.toBeInTheDocument();
  expect(screen.queryByText(/No request metrics recorded/)).not.toBeInTheDocument();
});

it('command centre denial names the MFA session requirement', async () => {
  fetcher.mockResolvedValue(ok({}, 403));
  render(<CommandCentrePanel authorization="t"/>);
  expect(await screen.findByText(/requires an operator MFA session/))
    .toBeInTheDocument();
});

it('does not fetch without authorization', () => {
  render(<><ApiHealthPanel authorization=""/><AttributionPanel authorization=""/></>);
  expect(fetcher).not.toHaveBeenCalled();
});

it('record lookup renders a summary and distinguishes 404 from failure', async () => {
  fetcher.mockResolvedValue(ok({
    experiment_id: 'exp-1', status: 'completed_research',
    created_at: '2026-12-23T00:00:00+00:00',
    manifest_sha256: 'a'.repeat(64), result_sha256: 'b'.repeat(64),
    receipt_sha256: 'c'.repeat(64), live_execution: false,
    deployment_authorized: false, inputs: { secret_shape: 'never rendered' },
  }));
  render(<RecordLookupPanel authorization="t"/>);
  fireEvent.change(screen.getByLabelText('Record ID'), { target: { value: 'exp-1' } });
  fireEvent.click(screen.getByRole('button', { name: 'Look up record' }));
  expect(await screen.findByText('completed_research')).toBeInTheDocument();
  expect(screen.queryByText(/never rendered/)).not.toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledWith('/api/control-plane/experiments/exp-1',
    expect.objectContaining({ headers: { Authorization: 'Bearer t' } }));

  fetcher.mockResolvedValue(ok({}, 404));
  fireEvent.change(screen.getByLabelText('Record ID'), { target: { value: 'exp-2' } });
  fireEvent.click(screen.getByRole('button', { name: 'Look up record' }));
  expect(await screen.findByText('No experiment recorded with this ID.'))
    .toBeInTheDocument();

  fetcher.mockResolvedValue(ok({}, 503));
  fireEvent.click(screen.getByRole('button', { name: 'Look up record' }));
  expect(await screen.findByText(/Record lookup unavailable\. Absence is not assumed\./))
    .toBeInTheDocument();
});

it('parsers reject live claims and inconsistent payloads', () => {
  expect(parseApiHealth({ ...health, live_execution: true })).toBeNull();
  expect(parseApiHealth({ ...health, data_store: 'unavailable' })).toBeNull();
  expect(parseDedicatedStatus({ ...dedicatedNotRun, gate_passed: true })).toBeNull();
  expect(parseDedicatedStatus({ ...dedicatedNotRun, live_trading_authorized: true }))
    .toBeNull();
  expect(parseDurableStorage({ ...durableUnconfigured, durable: true })).toBeNull();
  expect(parseAttribution({ ...attribution, live_trading_authorized: true })).toBeNull();
  expect(parseAttribution({ ...attribution, fill_count: 3 })).toBeNull();
  expect(parseExecutionTca({ ...tca, totals: null })).toBeNull();
  expect(parseExecutionTca({ ...tca, production_calibrated: true })).toBeNull();
  expect(parseCommandCentre({ ...commandCentre,
    incidents: { open: [], open_count: 0, kill_switch_latched: true } })).toBeNull();
  expect(parseMetrics('osiris_secret_total 1\n')).toBeNull();
  expect(parseMetrics(metricsText)?.requests).toHaveLength(1);
  expect(parseLookup('shadow-run', 'run-1', {
    run_id: 'run-1', initial_equity: '100', final_equity: '101', pnl: '1',
    fees: '0', risk_halted: false, fills: [], broker_orders: 1,
    live_execution: false,
  })).toBeNull();
  expect(parseLookup('signal-decision', 'dec-1', {
    decision_id: 'dec-1', resolved_side: 'BUY',
    resolution_reason: 'highest_priority_consensus',
    risk_override_applied: false, decision_sha256: 'd'.repeat(64),
    live_execution: false, execution_authorized: true,
  })).toBeNull();
});
