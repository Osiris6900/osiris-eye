import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { expect, test, vi } from 'vitest';
import { AdminCentre, scrubForDisplay } from '../AdminCentre';

type MockReply = { status: number; body: unknown };

function reply(status: number, body: unknown): MockReply {
  return { status, body };
}

function stubFetch(routes: Record<string, MockReply>) {
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  const mock = vi.fn(async (input: unknown, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, init });
    const key = Object.keys(routes)
      .sort((a, b) => b.length - a.length) // most specific route wins
      .find(candidate => url.includes(candidate));
    const route = key ? routes[key] : reply(404, {});
    return { status: route.status, ok: route.status < 300, json: async () => route.body };
  });
  vi.stubGlobal('fetch', mock);
  return calls;
}

const OVERVIEW = {
  schema: 'osiris.admin_overview.v1', generated_at: '2026-11-08T12:00:00Z',
  service: 'osiris-quant-api', api_version: '0.2.0', role: 'operator',
  roles_configured: ['operator'], ingestion_enabled: false,
  feeds: { adapter_count: 1, suspended_count: 0, stale_review_count: 0 },
  paper_initialized: true, active_alert_count: 1, risk_flag_count: 1,
  live_trading_authorized: false,
};
const NETWORK = {
  schema: 'osiris.admin_network_status.v1', generated_at: '2026-11-08T12:00:00Z',
  ingestion_enabled: false, kill_switch_env: 'OSIRIS_P2P_INGEST_ENABLED',
  outbox: { configured: false }, peer_telemetry: 'unavailable_in_quant_api_process',
  live_trading_authorized: false,
};
const FEEDS = {
  schema: 'osiris.admin_feeds_status.v1', generated_at: '2026-11-08T12:00:00Z',
  adapter_count: 1, suspended_count: 0, stale_review_count: 0,
  quality_review_max_age_seconds: 2592000,
  adapters: [{
    adapter: 'synthetic-authorized', entitled: true, suspended: false,
    instruments: ['SYNTH-PERP'],
    quality_review: { status: 'passed', reviewer: 'workstream-178-code-review',
      reviewed_at: '2026-11-08T00:00:00Z', age_seconds: 43200, fresh: true },
  }],
};
const PAPER = {
  schema: 'osiris.admin_paper_status.v1', generated_at: '2026-11-08T12:00:00Z',
  mode: 'synthetic-paper-only', initialized: true, cash: '9800',
  positions: [{ symbol: 'SYNTH-PERP', quantity: '2', average_cost: '100', mark: null }],
  fill_count: 1, pnl: { realized: '0', unrealized: null, equity: null },
  marks_available: false, live_trading_authorized: false,
};
const RISK = {
  schema: 'osiris.admin_risk_status.v1', generated_at: '2026-11-08T12:00:00Z',
  flag_count: 1,
  flags: [{ kind: 'ingestion_disabled', key: 'global', severity: 'warning',
    message: 'P2P ingestion kill switch is disabled' }],
  exposure: 'unavailable_without_marks', risk_gate: 'enforced',
  live_trading_authorized: false,
};
const MONITORING = {
  schema: 'osiris.admin_monitoring.v1', generated_at: '2026-11-08T12:00:00+00:00',
  read_only: true, live_trading_authorized: false,
  peer_health: {
    status: 'unavailable', reason: 'registry_file_absent', peer_count: null,
    trusted_count: null, public_untrusted_count: null, unclassified_count: null,
    omitted_count: null, nodes_truncated: false,
  },
  node_status: {
    status: 'unavailable', reason: 'not_configured', connected_peers: null,
    ingestion_enabled: false, authenticated_or_attested: false,
  },
  paper: {
    status: 'available', source_ledger: 'legacy_synthetic', mode: 'synthetic-paper-only',
    initialized: true, cash: '9800', position_count: 1, fill_count: 1,
    open_order_count: null, open_orders_reason: 'not_stored', realized_pnl: '0',
    unrealized_pnl: null, equity: null, kill_switch_active: null,
    live_trading_authorized: false,
  },
};
const OPERATIONS = {
  schema: 'osiris.admin_operations.v1', generated_at: '2026-11-08T12:00:00+00:00',
  read_only: true, live_trading_authorized: false,
  nodes: {
    status: 'enrolled_registry', reason: null, enrolled_count: 1, nodes_truncated: false,
    nodes: [{
      source: 'identity_registry', node_id: 'ab'.repeat(32), status: 'enrolled',
      trust_level: 'trusted', last_seen_at: '2026-11-08T12:00:00+00:00',
      last_seen_meaning: 'enrollment_or_reenrollment_not_liveness',
      version: null, version_reason: 'not_recorded', liveness: 'not_observed',
    }],
    local: {
      source: 'loopback_local_node', status: 'ready', reason: null,
      last_seen_at: '2026-11-08T12:00:00+00:00',
      last_seen_meaning: 'admin_probe_time_not_node_clock',
      version: '0.1.0', version_reason: 'reported', liveness: 'loopback_probe',
      authenticated_or_attested: false,
    },
  },
  paper_trading: {
    status: 'available', source_ledger: 'canonical_execution', mode: 'paper_only',
    kill_switch: {
      ingestion_enabled: false, ingestion_state: 'disabled',
      paper_execution_halted: true, paper_execution_state: 'halted',
      live_trading_authorized: false,
    },
    open_positions: [{ symbol: 'BTC-USD', quantity: '1', average_cost: '100' }],
    open_position_count: 1, positions_truncated: false, positions_reason: null,
    daily_loss_gate: {
      basis: 'realized_plus_adverse_unrealized', state: 'limit_reached', reason: null,
      realized_pnl: '-20', unrealized_pnl: '-5', adverse_daily_pnl: '-25', limit: '10', live_execution: false,
    },
    live_trading_authorized: false,
  },
};
const TRADING = {
  schema: 'osiris.admin_paper_trading.v1',
  generated_at: '2026-11-08T12:00:00+00:00',
  read_only: true, status: 'available', source_ledger: 'canonical_execution', mode: 'paper_only',
  live_trading_authorized: false, live_execution: false, broker_order_submitted: false,
  positions: [{ symbol: 'BTC-USD', quantity: '1', average_cost: '100' }],
  position_count: 1, positions_truncated: false, positions_reason: null,
  open_orders: [{
    client_order_id: 'open-buy', symbol: 'BTC-USD', side: 'BUY', state: 'accepted',
    quantity: '1', price: '50', leaves_quantity: '1',
  }],
  open_order_count: 1, open_orders_truncated: false, open_orders_reason: null,
  recent_orders: [{
    client_order_id: 'filled-buy', symbol: 'BTC-USD', side: 'BUY', state: 'filled', quantity: '1',
  }],
  recent_order_count: 1, recent_orders_truncated: false, recent_orders_reason: null,
  recent_orders_order: 'client_order_id',
  marked_exposure: {
    status: 'mark_to_market', market_value: '110', exposure: '110',
    exposure_basis: 'mark_to_market', cost_basis_gross: '100', marks_available: true,
  },
  kill_switch: {
    ingestion_enabled: false, paper_execution_halted: true,
    paper_execution_state: 'halted', live_trading_authorized: false,
  },
  risk_limits: {
    status: 'available', reason: null, live_execution: false,
    limits: {
      max_order_notional: '5000', max_position_notional: '8000',
      max_daily_loss: '1000', max_gross_exposure: '20000',
    },
  },
  risk_gate: 'enforced',
  risk_flags: [{
    kind: 'paper_execution_halted', severity: 'critical',
    message: 'Paper execution kill switch is active',
  }],
};
const ALERTS = {
  schema: 'osiris.admin_alert_list.v1',
  active: [{ schema: 'osiris.admin_alert.v1', alert_id: 'ingestion_disabled:global',
    kind: 'ingestion_disabled', severity: 'warning',
    message: 'P2P ingestion kill switch is disabled', status: 'active',
    raised_at: '2026-11-08T12:00:00Z', acknowledged_at: null, acknowledged_by: null }],
  acknowledged: [],
};

const AUDIT = {
  schema: 'osiris.admin_audit_log.v1',
  storage: 'process_memory_bounded_1000',
  erase_audit: 'denied_for_all_roles',
  entries: [
    { schema: 'osiris.admin_audit_entry.v1', recorded_at: '2026-11-08T12:00:00+00:00',
      role: 'operator', action: 'read_health', decision: 'allow', detail: '' },
    { schema: 'osiris.admin_audit_entry.v1', recorded_at: '2026-11-08T12:01:00+00:00',
      role: 'viewer', action: 'activate_kill_switch', decision: 'deny', detail: 'admin_permission_denied' },
  ],
};

function allOk(overrides: Record<string, MockReply> = {}) {
  return {
    '/admin/overview': reply(200, OVERVIEW),
    '/admin/monitoring': reply(200, MONITORING),
    '/admin/operations': reply(200, OPERATIONS),
    '/admin/network/status': reply(200, NETWORK),
    '/admin/feeds/status': reply(200, FEEDS),
    '/admin/paper/status': reply(200, PAPER),
    '/admin/paper': reply(200, TRADING),
    '/admin/risk/status': reply(200, RISK),
    '/admin/alerts': reply(200, ALERTS),
    '/admin/audit': reply(200, AUDIT),
    ...overrides,
  };
}

function connect() {
  fireEvent.change(screen.getByLabelText('Admin bearer token'), {
    target: { value: 'vtk-operator-7c1d55e0' },
  });
  fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
}

test('token gate renders first and never persists credentials', () => {
  const mock = vi.fn();
  vi.stubGlobal('fetch', mock);
  render(<AdminCentre />);
  expect(screen.getByLabelText('Admin bearer token')).toBeInTheDocument();
  expect(screen.getByText(/never stored, logged or displayed/)).toBeInTheDocument();
  expect(screen.getByText(/no live trading/i)).toBeInTheDocument();
  expect(mock).not.toHaveBeenCalled();
  expect(window.localStorage.length).toBe(0);
});

test('successful connect loads every section with the bearer token', async () => {
  const calls = stubFetch(allOk());
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText('operator')).toBeInTheDocument();
  expect(calls).toHaveLength(10);
  for (const call of calls) {
    expect(call.url).toContain('/admin/');
    expect((call.init?.headers as Record<string, string>).Authorization)
      .toBe('Bearer vtk-operator-7c1d55e0');
  }
  expect(screen.getAllByText('false').length).toBeGreaterThan(0); // ingestion state
  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect(await screen.findByText('9800')).toBeInTheDocument();
  expect(screen.getByText(/SYNTH-PERP: 2 units/)).toBeInTheDocument();
  expect(screen.getAllByText(/Unavailable without marks/).length).toBeGreaterThan(0);
  expect(screen.getByText('Recent fills unavailable.')).toBeInTheDocument();
  expect(window.localStorage.length).toBe(0);
});

test('authentication failure is surfaced without leaking state', async () => {
  stubFetch({
    '/admin/overview': reply(401, { detail: 'admin_authentication_required' }),
    '/admin/monitoring': reply(401, { detail: 'admin_authentication_required' }),
    '/admin/operations': reply(401, { detail: 'admin_authentication_required' }),
    '/admin/network/status': reply(401, { detail: 'admin_authentication_required' }),
    '/admin/feeds/status': reply(401, { detail: 'admin_authentication_required' }),
    '/admin/paper/status': reply(401, { detail: 'admin_authentication_required' }),
    '/admin/paper': reply(401, { detail: 'admin_authentication_required' }),
    '/admin/risk/status': reply(401, { detail: 'admin_authentication_required' }),
    '/admin/alerts': reply(401, { detail: 'admin_authentication_required' }),
  });
  render(<AdminCentre />);
  connect();
  expect(await screen.findAllByText(/authentication_failed/)).not.toHaveLength(0);
  expect(screen.queryByText('9800')).not.toBeInTheDocument();
  expect(window.localStorage.length).toBe(0);
});

test('per-section denial does not hide sections the role may read', async () => {
  stubFetch(allOk({
    '/admin/paper/status': reply(403, { detail: 'admin_permission_denied' }),
    '/admin/risk/status': reply(403, { detail: 'admin_permission_denied' }),
  }));
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText('operator')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect(await screen.findByRole('note')).toHaveTextContent('Access denied for this role.');
  fireEvent.click(screen.getByRole('button', { name: 'feeds' }));
  expect(await screen.findByText(/synthetic-authorized/)).toBeInTheDocument();
});

test('secret-shaped fields are scrubbed before rendering', async () => {
  const poisoned = {
    ...FEEDS,
    adapters: [{ ...FEEDS.adapters[0], api_token: 'vtk-should-never-render-99' }],
    dashboard_token: 'vtk-should-never-render-99',
  };
  stubFetch(allOk({ '/admin/feeds/status': reply(200, poisoned) }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'feeds' }));
  expect(await screen.findByText(/synthetic-authorized/)).toBeInTheDocument();
  expect(screen.queryByText(/vtk-should-never-render-99/)).not.toBeInTheDocument();
  expect(screen.queryByText(/api_token/)).not.toBeInTheDocument();
});

test('network, paper, risk and alerts stay read-only and show supported fields', async () => {
  const calls = stubFetch(allOk({
    '/admin/network/status': reply(200, {
      ...NETWORK,
      outbox: {
        configured: true, available: true, pending: 2, rejected: 1, delivered: 4,
        delivered_meaning: 'local_node_process_not_remote_receipt',
        rejection_reasons: [{ reason: 'observation_stale', count: 1 }],
      },
      peer_health: { status: 'unavailable', reason: 'unavailable_in_quant_api_process', peer_count: null },
    }),
    '/admin/paper/status': reply(200, {
      ...PAPER,
      cost_basis_gross: '200',
      market_value: null,
      open_orders: null,
      recent_fills: [{ side: 'BUY', symbol: 'SYNTH-PERP', quantity: '2', price: '100' }],
    }),
    '/admin/risk/status': reply(200, { ...RISK, cost_basis_gross: '200', exposure: 'unavailable_without_marks' }),
  }));
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText('operator')).toBeInTheDocument();
  expect(screen.getByText('unavailable')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'network' }));
  expect(await screen.findByText(/local node handoff, not remote peer receipts/)).toBeInTheDocument();
  expect(screen.getByText('4')).toBeInTheDocument();
  expect(screen.getByText('observation_stale: 1')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect(await screen.findByText('BUY SYNTH-PERP 2 @ 100')).toBeInTheDocument();
  expect(screen.getByText('200')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'risk' }));
  expect(await screen.findByText(/P2P ingestion kill switch is disabled/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'alerts' }));
  expect(await screen.findByText(/cannot acknowledge alerts/)).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Ack' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Revoke' })).not.toBeInTheDocument();
  expect(calls.every(call => call.init?.method === undefined)).toBe(true);
});

test('paper view identifies the execution account and displays stored open orders', async () => {
  stubFetch(allOk({
    '/admin/paper/status': reply(200, {
      ...PAPER, source_ledger: 'canonical_execution', reconciliation: { passed: true },
      cash: '798', marks_available: true, pnl: { realized: '0', unrealized: '18', equity: '1018' },
      open_orders: [{ client_order_id: 'partial-1', state: 'partially_filled' }],
      recent_fills: [{ side: 'BUY', symbol: 'BTC-USD', quantity: '1', price: '100' }],
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect(await screen.findByText(/Paper execution account/)).toBeInTheDocument();
  expect(screen.getByText('Open orders').parentElement).toHaveTextContent('1');
  expect(screen.getByText('BUY BTC-USD 1 @ 100')).toBeInTheDocument();
  expect(screen.getByText('Equity').parentElement).toHaveTextContent('1018');
  expect(screen.queryByText(/open orders are not stored/)).not.toBeInTheDocument();
});

test('paper view hides unverified balances after canonical reconciliation failure', async () => {
  stubFetch(allOk({
    '/admin/paper/status': reply(200, {
      ...PAPER, source_ledger: 'canonical_execution', cash: '987654321',
      reconciliation: { passed: false, breaks: ['cash'] },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect(await screen.findByRole('note')).toHaveTextContent('reconciliation unavailable or failed');
  expect(screen.queryByText('987654321')).not.toBeInTheDocument();
  expect(screen.queryByText('Realized P&L')).not.toBeInTheDocument();
});

test('blank token, loading, errors, empty states and disconnect stay honest', async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
  render(<AdminCentre />);
  fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
  expect(fetchMock).not.toHaveBeenCalled();
  expect(screen.getByRole('alert')).toHaveTextContent('Enter an admin bearer token');

  const resolvers: Array<{ url: string; resolve: (value: unknown) => void }> = [];
  vi.stubGlobal('fetch', (input: unknown) => new Promise(resolve => {
    resolvers.push({ url: String(input), resolve });
  }));
  connect();
  expect(await screen.findByText('Loading…')).toBeInTheDocument();
  expect(screen.queryByText('9800')).not.toBeInTheDocument();
  const first = resolvers.splice(0);
  fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }));
  expect(screen.getByLabelText('Admin bearer token')).toBeInTheDocument();
  connect();
  await screen.findByText('Loading…');
  const second = resolvers.splice(0);
  const bodyFor = (url: string, cash: string, role: string) => {
    if (url.includes('/admin/overview')) return { ...OVERVIEW, role };
    if (url.includes('/admin/monitoring')) return MONITORING;
    if (url.includes('/admin/operations')) return OPERATIONS;
    if (url.includes('/admin/paper/status')) return { ...PAPER, cash };
    if (url.includes('/admin/paper')) return TRADING;
    if (url.includes('/admin/alerts')) return {
      active: [], acknowledged: [], durable: false,
      storage: 'vtk-operator-7c1d55e0', active_count: 0, acknowledged_count: 0,
    };
    if (url.includes('/admin/risk/status')) return { ...RISK, flags: [], cost_basis_gross: null };
    if (url.includes('/admin/network/status')) return NETWORK;
    return FEEDS;
  };
  second.forEach(item => item.resolve({
    status: 200, ok: true, json: async () => bodyFor(item.url, '9800', 'operator'),
  }));
  fireEvent.click(screen.getByRole('button', { name: 'alerts' }));
  expect(await screen.findByText('No active alerts.')).toBeInTheDocument();
  expect(screen.getByText('No acknowledged alerts.')).toBeInTheDocument();
  expect(screen.getByText(/Alert durability unavailable/)).toBeInTheDocument();
  expect(screen.queryByText('vtk-operator-7c1d55e0')).not.toBeInTheDocument();
  first.forEach(item => item.resolve({
    status: 200, ok: true, json: async () => bodyFor(item.url, '1111', 'viewer'),
  }));
  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect(await screen.findByText('9800')).toBeInTheDocument();
  expect(screen.queryByText('1111')).not.toBeInTheDocument();
  expect(screen.queryByText('viewer')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'risk' }));
  expect(await screen.findByText('No active risk flags.')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'network' }));
  expect(screen.getAllByText('Unavailable').length).toBeGreaterThan(0);
  expect(screen.queryByText(/^0$/)).not.toBeInTheDocument();
});

test('backend and configuration errors do not render response secrets', async () => {
  stubFetch({
    '/admin/overview': reply(503, { detail: 'admin_not_configured', token: 'vtk-should-never-render-99' }),
    '/admin/monitoring': reply(500, { detail: 'vtk-should-never-render-99' }),
    '/admin/operations': reply(500, { detail: 'vtk-should-never-render-99' }),
    '/admin/network/status': reply(500, { detail: 'vtk-should-never-render-99' }),
    '/admin/feeds/status': reply(500, { detail: 'admin_response_redacted', leaked: 'vtk-should-never-render-99' }),
    '/admin/paper/status': reply(200, PAPER),
    '/admin/risk/status': reply(200, RISK),
    '/admin/alerts': reply(200, ALERTS),
  });
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText(/admin_not_configured/)).toBeInTheDocument();
  expect(screen.queryByText('9800')).not.toBeInTheDocument();
  expect(screen.queryByText(/vtk-should-never-render-99/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'network' }));
  expect(await screen.findByText(/http_500/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'feeds' }));
  expect(await screen.findByText(/admin_response_redacted/)).toBeInTheDocument();
  expect(screen.queryByText(/vtk-should-never-render-99/)).not.toBeInTheDocument();
});

test('enrolled registry lists nodes and hides key material', async () => {
  const trusted = 'ab'.repeat(32);
  const untrusted = 'cd'.repeat(32);
  stubFetch(allOk({
    '/admin/overview': reply(200, {
      ...OVERVIEW, peer_health: 'enrolled_registry', enrolled_peer_count: 2,
    }),
    '/admin/network/status': reply(200, {
      ...NETWORK,
      peer_telemetry: 'identity_enrollment_not_live_sessions',
      peer_health: {
        status: 'enrolled_registry',
        peer_count: 2,
        trusted_count: 1,
        public_untrusted_count: 1,
        nodes_truncated: false,
        nodes: [
          {
            node_id: trusted, trust_level: 'trusted',
            enrolled_at: '2026-11-08T12:00:00+00:00', public_key: 'should-not-render',
          },
          {
            node_id: untrusted, trust_level: 'public_untrusted',
            enrolled_at: '2026-11-08T12:01:00+00:00',
          },
          { node_id: 'not-a-node', trust_level: 'token=supersecretvalue', enrolled_at: 'nope' },
        ],
      },
    }),
  }));
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText('Enrolled registry')).toBeInTheDocument();
  expect(screen.getByText('2')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'network' }));
  expect(await screen.findByText(/not a live session or health probe/)).toBeInTheDocument();
  // One malformed node makes the whole list unavailable: silently
  // dropping it would present a partial registry as complete.
  expect(screen.getByText('Node list unavailable.')).toBeInTheDocument();
  expect(screen.queryByText(new RegExp(trusted))).not.toBeInTheDocument();
  expect(screen.queryByText(new RegExp(untrusted))).not.toBeInTheDocument();
  expect(screen.queryByText(/should-not-render/)).not.toBeInTheDocument();
  expect(screen.queryByText(/supersecretvalue/)).not.toBeInTheDocument();
  expect(screen.queryByText(/not-a-node/)).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Revoke' })).not.toBeInTheDocument();
});

test('network shows validated local peer metrics and hides untrusted fields', async () => {
  stubFetch(allOk({
    '/admin/network/status': reply(200, {
      ...NETWORK,
      peer_telemetry: 'local_node_peer_metrics',
      local_peer_metrics: {
        status: 'observed',
        source: 'loopback_local_node',
        scope: 'local-node-process',
        peer_count: 1,
        latency_kind: 'verified_receipt_admission_ack',
        independent_host_provenance_verified: false,
        authenticated_or_attested: false,
        live_trading_authorized: false,
        evidence_class: 'single_process_loopback_probe',
        private_key: 'never-render',
        peers: [{
          peer_id: '12D3KooWAdminPeerMetricsExamp1e',
          connected: true,
          connections: 2,
          disconnects: 1,
          published_messages: 4,
          cryptographically_verified_receipts: 3,
          unconfirmed_timeouts: 1,
          latency_history: [{ elapsed_ms: 10, receipt_latency_ms: 75 }],
          private_key: 'never-render',
        }],
      },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'network' }));
  expect(await screen.findByText(/not an independent-host measurement/)).toBeInTheDocument();
  expect(screen.getByText('Local verified-receipt metrics')).toBeInTheDocument();
  expect(screen.getByText('12D3KooWAdminPeerMetricsExamp1e')).toBeInTheDocument();
  expect(screen.getByText('Verified receipts').parentElement).toHaveTextContent('3');
  expect(screen.getByText('Latest receipt latency ms').parentElement).toHaveTextContent('75');
  expect(screen.getByText('Unconfirmed timeouts').parentElement).toHaveTextContent('1');
  expect(screen.queryByText(/never-render/)).not.toBeInTheDocument();
  expect(screen.queryByText(/independent-host acceptance/)).not.toBeInTheDocument();
});

test('invalid local peer metrics do not render counts', async () => {
  stubFetch(allOk({
    '/admin/network/status': reply(200, {
      ...NETWORK,
      local_peer_metrics: {
        status: 'observed',
        scope: 'local-node-process',
        peer_count: 1,
        latency_kind: 'verified_receipt_admission_ack',
        independent_host_provenance_verified: false,
        authenticated_or_attested: false,
        live_trading_authorized: false,
        peers: [{
          peer_id: '12D3KooWAdminPeerMetricsExamp1e',
          connected: true,
          connections: 9,
          disconnects: 0,
          published_messages: 0,
          cryptographically_verified_receipts: 8,
          unconfirmed_timeouts: 0,
          latency_history: [],
        }],
      },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'network' }));
  expect(await screen.findByText(/failed local validation/)).toBeInTheDocument();
  expect(screen.queryByText('12D3KooWAdminPeerMetricsExamp1e')).not.toBeInTheDocument();
  expect(screen.queryByText(/^9$/)).not.toBeInTheDocument();
  expect(screen.queryByText(/^8$/)).not.toBeInTheDocument();
});

test('risk and alerts show a receipt-timeout warning from the API', async () => {
  const message = 'Peer 12D3KooWAdminPeerMetricsExamp1e has 2 unconfirmed receipt timeouts since this local process started.';
  stubFetch(allOk({
    '/admin/risk/status': reply(200, {
      ...RISK,
      flag_count: 1,
      flags: [{ kind: 'peer_receipt_timeout', key: 'abc', severity: 'warning', message }],
    }),
    '/admin/alerts': reply(200, {
      ...ALERTS,
      active: [{ schema: 'osiris.admin_alert.v1', alert_id: 'peer_receipt_timeout:abc',
        kind: 'peer_receipt_timeout', severity: 'warning', message,
        status: 'active', raised_at: '2026-12-05T21:00:00+00:00' }],
      active_count: 1,
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'risk' }));
  expect(await screen.findByText(`[warning] ${message}`)).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'alerts' }));
  expect(await screen.findByText(new RegExp(message))).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Ack' })).not.toBeInTheDocument();
});

test('uninitialized paper is distinct from an empty position book', async () => {
  stubFetch(allOk({
    '/admin/paper/status': reply(200, { ...PAPER, initialized: false, cash: null, positions: [], recent_fills: [] }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect(await screen.findByText(/Paper ledger not initialized/)).toBeInTheDocument();
  expect(screen.queryByText('9800')).not.toBeInTheDocument();
  expect(screen.queryByText('No open paper positions.')).not.toBeInTheDocument();
});

test('scrubForDisplay drops credential keys at any depth', () => {
  const cleaned = scrubForDisplay({
    keep: 'value',
    nested: [{ api_token: 'x' }, { deep: { Authorization: 'y' }, fine: 1 }],
  }) as Record<string, unknown>;
  expect(cleaned.keep).toBe('value');
  expect(JSON.stringify(cleaned)).not.toContain('api_token');
  expect(JSON.stringify(cleaned)).not.toContain('Authorization');
  expect(JSON.stringify(cleaned)).toContain('fine');
  const redacted = scrubForDisplay({ note: 'leak vtk-operator-7c1d55e0' }, 'vtk-operator-7c1d55e0');
  expect(JSON.stringify(redacted)).not.toContain('vtk-operator-7c1d55e0');
  expect(JSON.stringify(redacted)).toContain('[redacted]');
});


test('monitoring panel shows peer health, node status and read-only paper operations', async () => {
  const calls = stubFetch(allOk({
    '/admin/monitoring': reply(200, {
      ...MONITORING,
      peer_health: {
        status: 'enrolled_registry', peer_count: 2, trusted_count: 1,
        public_untrusted_count: 1, unclassified_count: 0, omitted_count: 0,
        nodes_truncated: false, public_key: 'should-not-render',
      },
      node_status: {
        status: 'observed', ready: true, ingestion_enabled: false,
        connected_peers: 4, bootstrap_peers_connected: 1, bootstrap_peers_total: 2,
        relay_configured: false, relay_reservations: 0, relays_total: 0,
        uptime_seconds: 12, authenticated_or_attested: false, peer_id: 'sensitive-node-identity',
      },
      paper: {
        ...MONITORING.paper, open_order_count: 1, open_orders_reason: null,
        client_order_id: 'order-secret',
      },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'monitoring' }));
  expect(await screen.findByText(/Enrollment counts only/)).toBeInTheDocument();
  expect(screen.getByText('Enrolled nodes').parentElement).toHaveTextContent('2');
  expect(screen.getByText('Trusted').parentElement).toHaveTextContent('1');
  expect(screen.getByText(/not a network-wide peer count/)).toBeInTheDocument();
  expect(screen.getByText('Connected peers (local node)').parentElement).toHaveTextContent('4');
  expect(screen.getByText('Bootstrap peers configured').parentElement).toHaveTextContent('2');
  expect(screen.getByText(/Legacy synthetic account/)).toBeInTheDocument();
  expect(screen.getByText('Cash').parentElement).toHaveTextContent('9800');
  expect(screen.getByText('Open orders').parentElement).toHaveTextContent('1');
  expect(screen.getByText('Live trading authorized').parentElement).toHaveTextContent('false');
  expect(screen.getByText(/Read-only monitoring. This panel does not place orders/)).toBeInTheDocument();
  expect(screen.queryByText(/should-not-render/)).not.toBeInTheDocument();
  expect(screen.queryByText(/sensitive-node-identity/)).not.toBeInTheDocument();
  expect(screen.queryByText(/order-secret/)).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Ack' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Revoke' })).not.toBeInTheDocument();
  expect(calls.filter(call => call.url.includes('/admin/monitoring')).every(
    call => call.init?.method === undefined
      && (call.init?.headers as Record<string, string>).Authorization === 'Bearer vtk-operator-7c1d55e0',
  )).toBe(true);
});

test('monitoring keeps node health visible when paper is denied or unavailable', async () => {
  stubFetch(allOk({
    '/admin/monitoring': reply(200, {
      ...MONITORING,
      peer_health: {
        status: 'enrolled_registry', peer_count: 3, trusted_count: 3,
        public_untrusted_count: 0, unclassified_count: 0, omitted_count: 0,
      },
      node_status: { status: 'unavailable', reason: 'health_unreachable_or_invalid', connected_peers: 9 },
      paper: { status: 'permission_denied', cash: '9800', source_ledger: 'legacy_synthetic' },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'monitoring' }));
  expect(await screen.findByText(/Enrollment counts only/)).toBeInTheDocument();
  expect(screen.getByText('Enrolled nodes').parentElement).toHaveTextContent('3');
  expect(screen.getByText(/Local node health could not be read/)).toBeInTheDocument();
  expect(screen.getByRole('note')).toHaveTextContent('Access denied for this role.');
  expect(screen.queryByText('9800')).not.toBeInTheDocument();
  expect(screen.queryByText(/^9$/)).not.toBeInTheDocument();
});

test('monitoring hides paper balances when reconciliation failed', async () => {
  stubFetch(allOk({
    '/admin/monitoring': reply(200, {
      ...MONITORING,
      paper: { status: 'reconciliation_unavailable', cash: '987654321', source_ledger: 'canonical_execution' },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'monitoring' }));
  expect(await screen.findByRole('note')).toHaveTextContent('reconciliation unavailable or failed');
  expect(screen.queryByText('987654321')).not.toBeInTheDocument();
  expect(screen.queryByText('Cash')).not.toBeInTheDocument();
});

test('monitoring section surfaces loading and errors without rendering secrets', async () => {
  const pending: Array<{ url: string; resolve: (value: unknown) => void }> = [];
  vi.stubGlobal('fetch', (input: unknown) => new Promise(resolve => {
    pending.push({ url: String(input), resolve });
  }));
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText('Loading…')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'monitoring' }));
  expect(screen.getByText('Loading…')).toBeInTheDocument();
  expect(screen.queryByText('9800')).not.toBeInTheDocument();
  pending.splice(0).forEach(item => item.resolve({
    status: item.url.includes('/admin/monitoring') ? 500 : 200,
    ok: !item.url.includes('/admin/monitoring'),
    json: async () => item.url.includes('/admin/monitoring')
      ? { detail: 'vtk-should-never-render-99', token: 'vtk-should-never-render-99' }
      : item.url.includes('/admin/overview') ? OVERVIEW : MONITORING,
  }));
  expect(await screen.findByRole('alert')).toHaveTextContent('http_500');
  expect(screen.queryByText(/vtk-should-never-render-99/)).not.toBeInTheDocument();
  expect(screen.queryByText('9800')).not.toBeInTheDocument();
});

test('SQLite alert history displays durability without enabling acknowledgement', async () => {
  stubFetch(allOk({
    '/admin/alerts': reply(200, {
      storage: 'sqlite', durable: true, initialized: true,
      active_count: 1, acknowledged_count: 0,
      active: [{ alert_id: 'ingestion_disabled:global', kind: 'ingestion_disabled', key: 'global', severity: 'warning', message: 'P2P ingestion disabled', raised_at: '2026-11-08T12:00:00+00:00' }],
      acknowledged: [],
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'alerts' }));
  expect(await screen.findByText(/kept in the local database across restarts/)).toBeInTheDocument();
  expect(screen.getByText(/cannot acknowledge alerts/)).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Ack' })).not.toBeInTheDocument();
});

test('operations view shows node status, paper halt, positions and the daily loss gate', async () => {
  const calls = stubFetch(allOk());
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'operations' }));
  expect(await screen.findByText('0.1.0')).toBeInTheDocument();
  expect(screen.getByText(/ready/)).toBeInTheDocument();
  expect(screen.getByText(/last seen 2026-11-08T12:00:00\+00:00 · version Unavailable/)).toBeInTheDocument();
  expect(screen.getByText('Halted')).toBeInTheDocument();
  expect(screen.getByText('Limit reached')).toBeInTheDocument();
  expect(screen.getByText('Unrealized P&L used for loss gate')).toBeInTheDocument();
  expect(screen.getByText('-5')).toBeInTheDocument();
  expect(screen.getByText('P&L used for loss gate')).toBeInTheDocument();
  expect(screen.getByText('-25')).toBeInTheDocument();
  expect(screen.getByText('BTC-USD: 1 units · average cost 100')).toBeInTheDocument();
  expect(screen.getByText('Disabled')).toBeInTheDocument();
  expect(screen.getByText(/does not place orders, change ingestion, or change the paper halt/)).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /place|kill|revoke|ack/i })).not.toBeInTheDocument();
  expect(calls.filter(call => call.url.includes('/admin/operations')).every(
    call => call.init?.method == null || call.init.method === 'GET',
  )).toBe(true);
});

test('operations keeps node status visible when paper trading is denied or empty', async () => {
  stubFetch(allOk({
    '/admin/operations': reply(200, {
      ...OPERATIONS,
      paper_trading: {
        status: 'permission_denied',
        kill_switch: { ingestion_enabled: true, ingestion_state: 'enabled', paper_execution_halted: null, paper_execution_state: 'permission_denied', live_trading_authorized: false },
        open_positions: null, daily_loss_gate: { state: 'permission_denied', realized_pnl: null, limit: null, live_execution: false },
        live_trading_authorized: false,
      },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'operations' }));
  expect(await screen.findByText('0.1.0')).toBeInTheDocument();
  expect(screen.getByText('Enabled')).toBeInTheDocument();
  expect(screen.getByText('Access denied for this role.')).toBeInTheDocument();
  expect(screen.queryByText('BTC-USD: 1 units · average cost 100')).not.toBeInTheDocument();
  expect(screen.queryByText('Limit reached')).not.toBeInTheDocument();
  expect(screen.queryByText('-20')).not.toBeInTheDocument();
});

test('operations shows empty positions and a stored-gate gap without inventing numbers', async () => {
  stubFetch(allOk({
    '/admin/operations': reply(200, {
      ...OPERATIONS,
      nodes: {
        ...OPERATIONS.nodes,
        enrolled_count: 0,
        nodes: [],
        local: { ...OPERATIONS.nodes.local, status: 'unavailable', reason: 'not_configured', version: null, last_seen_at: null },
      },
      paper_trading: {
        status: 'available',
        kill_switch: { ingestion_enabled: false, ingestion_state: 'disabled', paper_execution_halted: null, paper_execution_state: 'not_stored', live_trading_authorized: false },
        open_positions: [], open_position_count: 0, positions_truncated: false,
        daily_loss_gate: { state: 'not_stored', realized_pnl: null, limit: null, live_execution: false },
        live_trading_authorized: false,
      },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'operations' }));
  expect(await screen.findByText('No enrolled nodes.')).toBeInTheDocument();
  expect(screen.getByText(/Local node health is not configured/)).toBeInTheDocument();
  expect(screen.getByText('No open paper positions.')).toBeInTheDocument();
  expect(screen.getAllByText('Not stored on this paper ledger').length).toBeGreaterThan(0);
  expect(screen.queryByText('BTC-USD: 1 units · average cost 100')).not.toBeInTheDocument();
});

test('operations surfaces loading and errors without rendering secrets', async () => {
  const pending: Array<{ url: string; resolve: (value: unknown) => void }> = [];
  vi.stubGlobal('fetch', (input: unknown) => new Promise(resolve => {
    pending.push({ url: String(input), resolve });
  }));
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText('Loading…')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'operations' }));
  expect(screen.getByText('Loading…')).toBeInTheDocument();
  pending.splice(0).forEach(item => item.resolve({
    status: item.url.includes('/admin/operations') ? 500 : 200,
    ok: !item.url.includes('/admin/operations'),
    json: async () => item.url.includes('/admin/operations')
      ? { detail: 'vtk-should-never-render-99', token: 'vtk-should-never-render-99' }
      : OVERVIEW,
  }));
  expect(await screen.findByRole('alert')).toHaveTextContent('http_500');
  expect(screen.queryByText(/vtk-should-never-render-99/)).not.toBeInTheDocument();
  expect(screen.queryByText('BTC-USD')).not.toBeInTheDocument();
});

test('paper trading book shows positions, orders, marked exposure and risk limits', async () => {
  const calls = stubFetch(allOk());
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'trading' }));
  expect(await screen.findByText(/Paper only. This view does not place orders/)).toBeInTheDocument();
  expect(screen.getByText('BTC-USD: 1 units · average cost 100')).toBeInTheDocument();
  expect(screen.getByText('BUY BTC-USD 1 @ 50 · accepted · leaves 1')).toBeInTheDocument();
  expect(screen.getByText('BUY BTC-USD 1 · filled')).toBeInTheDocument();
  expect(screen.getByText(/ordered by client order id, not by time/)).toBeInTheDocument();
  expect(screen.getByText('Marked exposure').parentElement).toHaveTextContent('110');
  expect(screen.getByText('Max order notional').parentElement).toHaveTextContent('5000');
  expect(screen.getByText('Max gross exposure').parentElement).toHaveTextContent('20000');
  expect(screen.getByText('Paper execution halt').parentElement).toHaveTextContent('Halted');
  expect(screen.getByText('Paper execution kill switch is active')).toBeInTheDocument();
  expect(screen.getByText('Live trading authorized').parentElement).toHaveTextContent('false');
  expect(screen.queryByRole('button', { name: 'Ack' })).not.toBeInTheDocument();
  expect(calls.filter(call => call.url.includes('/admin/paper') && !call.url.includes('/admin/paper/status')).every(
    call => call.init?.method === undefined
      && (call.init?.headers as Record<string, string>).Authorization === 'Bearer vtk-operator-7c1d55e0',
  )).toBe(true);
});

test('paper trading book denies an unauthorized section without showing the book', async () => {
  stubFetch(allOk({
    '/admin/paper': reply(403, { detail: 'admin_permission_denied', cash: '999999', symbol: 'BTC-USD' }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'trading' }));
  expect(await screen.findByRole('note')).toHaveTextContent('Access denied for this role.');
  expect(screen.queryByText('999999')).not.toBeInTheDocument();
  expect(screen.queryByText('BTC-USD: 1 units · average cost 100')).not.toBeInTheDocument();
  expect(screen.queryByText('Max order notional')).not.toBeInTheDocument();
});

test('paper trading book hides orders and marks when reconciliation failed', async () => {
  stubFetch(allOk({
    '/admin/paper': reply(200, {
      ...TRADING,
      status: 'reconciliation_unavailable',
      positions: [{ symbol: 'BTC-USD', quantity: '9', average_cost: '999999' }],
      open_orders: [{ client_order_id: 'secret-order', symbol: 'BTC-USD', side: 'BUY', state: 'accepted', quantity: '1', price: '10' }],
      recent_orders: null,
      marked_exposure: {
        status: 'unavailable', market_value: '999999', exposure: '999999',
        exposure_basis: 'unavailable', cost_basis_gross: null, marks_available: false,
      },
      risk_limits: { status: 'reconciliation_unavailable', reason: 'reconciliation_unavailable', limits: { max_order_notional: '999999' }, live_execution: false },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'trading' }));
  expect(await screen.findByRole('note')).toHaveTextContent('reconciliation unavailable or failed');
  expect(screen.queryByText('999999')).not.toBeInTheDocument();
  expect(screen.queryByText(/secret-order/)).not.toBeInTheDocument();
  expect(screen.queryByText('BTC-USD: 9 units · average cost 999999')).not.toBeInTheDocument();
  expect(screen.getByText(/Risk limits are unavailable until reconciliation passes/)).toBeInTheDocument();
});

test('paper trading book surfaces loading and errors without rendering secrets', async () => {
  const pending: Array<{ url: string; resolve: (value: unknown) => void }> = [];
  vi.stubGlobal('fetch', (input: unknown) => new Promise(resolve => {
    pending.push({ url: String(input), resolve });
  }));
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText('Loading…')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'trading' }));
  expect(screen.getByText('Loading…')).toBeInTheDocument();
  expect(screen.queryByText('110')).not.toBeInTheDocument();
  pending.splice(0).forEach(item => item.resolve({
    status: item.url.includes('/admin/paper') && !item.url.includes('/admin/paper/status') ? 500 : 200,
    ok: !(item.url.includes('/admin/paper') && !item.url.includes('/admin/paper/status')),
    json: async () => item.url.includes('/admin/paper') && !item.url.includes('/admin/paper/status')
      ? { detail: 'vtk-should-never-render-99', token: 'vtk-should-never-render-99' }
      : item.url.includes('/admin/overview') ? OVERVIEW : TRADING,
  }));
  expect(await screen.findByRole('alert')).toHaveTextContent('http_500');
  expect(screen.queryByText(/vtk-should-never-render-99/)).not.toBeInTheDocument();
  expect(screen.queryByText('110')).not.toBeInTheDocument();
  expect(screen.queryByText('BTC-USD: 1 units · average cost 100')).not.toBeInTheDocument();
});

test('scrubForDisplay catches separator/casing variants and proto keys', () => {
  const cleaned = scrubForDisplay(JSON.parse(
    '{"keep":1,"privateKey":"a","x-api-key":"b","seed_phrase":"c",'
    + '"totp_code":"d","__proto__":{"polluted":true},"nested":{"signingKey":"e"}}',
  )) as Record<string, unknown>;
  expect(cleaned.keep).toBe(1);
  expect(JSON.stringify(cleaned)).not.toContain('"a"');
  expect(JSON.stringify(cleaned)).not.toContain('seed_phrase');
  expect(({} as Record<string, unknown>).polluted).toBeUndefined();
  expect(Object.getPrototypeOf(cleaned)).toBe(Object.prototype);
});

test('denied or unknown paper status never surfaces carried amounts', async () => {
  stubFetch(allOk({
    '/admin/paper': reply(200, {
      ...TRADING, status: 'permission_denied',
      marked_exposure: { status: 'mark_to_market', market_value: '777001', cost_basis_gross: '777002' },
    }),
    '/admin/operations': reply(200, {
      ...OPERATIONS,
      paper_trading: {
        ...OPERATIONS.paper_trading, status: 'mystery',
        daily_loss_gate: {
          state: 'clear', realized_pnl: '777003', unrealized_pnl: '777004',
          adverse_daily_pnl: '777005', limit: '777006', live_execution: false,
        },
      },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'trading' }));
  expect(await screen.findByText('Access denied for this role.')).toBeInTheDocument();
  for (const value of ['777001', '777002', '5000']) {
    expect(screen.queryByText(value)).not.toBeInTheDocument();
  }
  fireEvent.click(screen.getByRole('button', { name: 'operations' }));
  await screen.findByText(/Paper trading status unavailable/);
  for (const value of ['777003', '777004', '777005', '777006']) {
    expect(screen.queryByText(value)).not.toBeInTheDocument();
  }
});

test('malformed paper fields render unavailable, never raw or undefined', async () => {
  stubFetch(allOk({
    '/admin/paper/status': reply(200, {
      ...PAPER, initialized: 'true', cash: 'not-money', fill_count: 'many',
      pnl: { realized: { nested: 1 }, unrealized: '18', equity: '1018' },
      positions: [null], live_trading_authorized: 'false',
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect(await screen.findByText(/Paper ledger not initialized/)).toBeInTheDocument();
  expect(screen.queryByText('not-money')).not.toBeInTheDocument();
  expect(screen.queryByText('1018')).not.toBeInTheDocument();
  expect(screen.queryByText('undefined')).not.toBeInTheDocument();
});

test('admin requests bypass HTTP caches and snapshot age is labelled', async () => {
  const calls = stubFetch(allOk());
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  expect(calls.every(call => call.init?.cache === 'no-store')).toBe(true);
  expect(screen.getByText(/Snapshot loaded at/)).toBeInTheDocument();
});

test('unknown cash balance renders ?? placeholder, never a fabricated zero', async () => {
  stubFetch(allOk({
    '/admin/paper/status': reply(200, { ...PAPER, cash: 'not-money' }),
    '/admin/monitoring': reply(200, {
      ...MONITORING, paper: { ...MONITORING.paper, cash: null },
    }),
  }));
  render(<AdminCentre />);
  connect();
  await screen.findByText('operator');
  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect((await screen.findByText('Cash')).parentElement).toHaveTextContent('??');
  expect(screen.queryByText('not-money')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'monitoring' }));
  expect((await screen.findByText('Cash')).parentElement).toHaveTextContent('??');
});

test('audit section renders admin decisions and labels process-memory storage honestly', async () => {
  const calls = stubFetch(allOk());
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText('operator')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'audit' }));
  expect(await screen.findByText(/operator · read_health · allow/)).toBeInTheDocument();
  expect(screen.getByText(/viewer · activate_kill_switch · deny · admin_permission_denied/)).toBeInTheDocument();
  expect(screen.getByText(/not a durable compliance archive/)).toBeInTheDocument();
  expect(calls.some(call => call.url.includes('/admin/audit'))).toBe(true);
  expect(calls.every(call => call.init?.method === undefined)).toBe(true);
});

test('empty audit log is distinct from a malformed unavailable one', async () => {
  stubFetch(allOk({ '/admin/audit': reply(200, { ...AUDIT, entries: [] }) }));
  const view = render(<AdminCentre />);
  connect();
  expect(await screen.findByText('operator')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'audit' }));
  expect(await screen.findByText('No audit entries recorded in this process.')).toBeInTheDocument();
  view.unmount();

  stubFetch(allOk({
    '/admin/audit': reply(200, { ...AUDIT, entries: [{ ...AUDIT.entries[0], decision: 'maybe' }] }),
  }));
  render(<AdminCentre />);
  connect();
  expect(await screen.findByText('operator')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'audit' }));
  expect(await screen.findByText(/Audit log unavailable/)).toBeInTheDocument();
  expect(screen.queryByText('No audit entries recorded in this process.')).not.toBeInTheDocument();
});
