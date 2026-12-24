import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { AdminCentre, scrubForDisplay } from '../AdminCentre';
import { parseBars, parseDashboard } from '../dashboardData';
import { RBAC_ROUTES, parseRbacSummary } from '../RbacRoutePanels';
import { SecuritySetup } from '../SecuritySetup';
import { parseSystemsStatus } from '../SystemsStatusPanel';

// Slice D next-gaps: coerced/unverified claims, stale health, fabricated
// expiry, unbounded bars, and silent drops must fail closed (paper-only).

const spec = RBAC_ROUTES.find(route => route.id === 'market-bars')!;

it('rbac: coerced dangerous claims are rejected, not rendered', () => {
  for (const bad of ['true', 1, 'yes', null]) {
    expect(parseRbacSummary(spec, {
      status: 'ok', licensed: bad, live_execution: false,
    })).toBeNull();
    expect(parseRbacSummary(spec, {
      status: 'ok', live_trading_authorized: bad,
    })).toBeNull();
    expect(parseRbacSummary(spec, {
      status: 'ok', providers: [{ provider: 'x', licensed: bad }],
    })).toBeNull();
  }
});

it('rbac: unchecked verified claims never render as Yes', () => {
  for (const claim of [
    { connectivity_verified: true },
    { vendor_rights_verified: 'true' },
    { schedule_verified: 1 },
    { independently_verified: true },
    { global_coverage_complete: true },
    { real_time_all_markets_verified: true },
    { providers: [{ provider: 'x', connectivity_verified: true }] },
  ]) {
    expect(parseRbacSummary(spec, { status: 'ok', ...claim })).toBeNull();
  }
  // Honest false claims still render.
  expect(parseRbacSummary(spec, {
    status: 'ok', licensed: false, connectivity_verified: false,
  })).not.toBeNull();
});

it('rbac: stale or future generated_at snapshot is rejected', () => {
  const stale = new Date(Date.now() - 3_600_000).toISOString();
  const future = new Date(Date.now() + 3_600_000).toISOString();
  expect(parseRbacSummary(spec, { status: 'ok', generated_at: stale })).toBeNull();
  expect(parseRbacSummary(spec, { status: 'ok', generated_at: future })).toBeNull();
  expect(parseRbacSummary(spec, { status: 'ok', generated_at: 'not-a-date' })).toBeNull();
  expect(parseRbacSummary(spec, {
    status: 'ok', generated_at: new Date().toISOString(),
  })).not.toBeNull();
});

function systemsPayload(lastRun: string) {
  const systems = Array.from({ length: 70 }, (_, i) => ({
    id: `system_${i}`, name: `System ${i}`, status: 'foundation',
    health: i === 0 ? 'healthy' : 'unknown',
    last_run: i === 0 ? lastRun : null,
  }));
  return {
    schema: 'osiris.systems_status.v1', expected_systems: 70,
    total_systems: 70, coverage_met: true,
    generated_at: new Date().toISOString(), systems,
    mode: 'paper_only', execution_enabled: false,
    live_trading_authorized: false,
  };
}

it('systems: an old last_run is not shown as currently healthy', () => {
  const old = new Date(Date.now() - 30 * 24 * 3_600_000).toISOString();
  const parsed = parseSystemsStatus(systemsPayload(old));
  expect(parsed?.systems[0].health).not.toBe('healthy');
  const fresh = parseSystemsStatus(systemsPayload(new Date().toISOString()));
  expect(fresh?.systems[0].health).toBe('healthy');
});

const authResponse = (data: unknown) => ({
  ok: true, status: 200, text: async () => JSON.stringify(data),
});

it('security: missing expiry fabricates no seed/session lifetime', async () => {
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(authResponse({ secret: 'A'.repeat(32) }))
    .mockResolvedValueOnce(authResponse({ session_token: 's'.repeat(43) })));
  const onAuthorization = vi.fn();
  render(<SecuritySetup authorization="role-token" onAuthorization={onAuthorization} />);
  fireEvent.click(screen.getByRole('button', { name: 'Enroll authenticator' }));
  expect(await screen.findByRole('alert')).toBeInTheDocument();
  expect(screen.queryByLabelText('Authenticator setup key')).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('Authenticator code'),
    { target: { value: '123456' } });
  fireEvent.click(screen.getByRole('button', { name: 'Start MFA session' }));
  expect(await screen.findByRole('alert')).toBeInTheDocument();
  expect(onAuthorization).not.toHaveBeenCalledWith(
    expect.stringContaining('Session '));
  expect(screen.queryByText(/MFA session active/)).not.toBeInTheDocument();
});

it('dashboard bars: unbounded OHLC/volume are withheld', () => {
  const start = new Date(Date.now() - 3_600_000).toISOString();
  const end = new Date().toISOString();
  const bar = {
    symbol: 'BTC-USD', event_time: start, available_at: start,
    open: 100, high: 102, low: 99, close: 101, volume: 4,
  };
  const data = {
    provider: 'fixture', symbol: 'BTC-USD', mode: 'synthetic',
    entitlement: 'offline_fixture', live_execution: false,
    window_start: start, window_end: end, bars_returned: 1, bars: [bar],
  };
  expect(parseBars(data, 'fixture', 'BTC-USD', start, end).bars).toHaveLength(1);
  for (const bad of [
    { ...bar, open: 1e100, high: 1e100, low: 1e100, close: 1e100 },
    { ...bar, volume: 1e100 },
    { ...bar, volume: Number.MAX_VALUE },
  ]) {
    expect(() => parseBars({ ...data, bars: [bad] },
      'fixture', 'BTC-USD', start, end)).toThrow();
  }
});

it('dashboard: generated_at far in the future is rejected', () => {
  const snapshot = {
    schema: 'osiris.dashboard.v1', role: 'analyst',
    live_trading_authorized: false, research_access: 'allowed',
    network: {}, feeds: {}, paper: {}, risk: {}, pipeline: {},
    providers: [{ provider: 'coinbase-public', mode: 'synthetic',
      available: true, supported_asset_classes: ['crypto'] }],
  };
  expect(parseDashboard({
    ...snapshot, generated_at: new Date().toISOString(),
  }).role).toBe('analyst');
  expect(() => parseDashboard({
    ...snapshot,
    generated_at: new Date(Date.now() + 30_000).toISOString(),
  })).toThrow();
});

it('admin scrub: over-cap arrays are unavailable, not silently truncated', () => {
  const big = Array.from({ length: 1001 }, (_, i) => ({ i }));
  expect(scrubForDisplay({ active: big })).toEqual({ active: null });
  expect(scrubForDisplay({ active: big.slice(0, 1000) }))
    .toEqual({ active: big.slice(0, 1000) });
});

function adminFetch(overrides: Record<string, unknown>) {
  const bodies: Record<string, unknown> = {
    '/admin/overview': { role: 'operator', live_trading_authorized: false },
    '/admin/monitoring': {},
    '/admin/operations': {
      nodes: { status: 'unavailable' },
      paper_trading: {
        status: 'available', source_ledger: 'canonical_execution',
        mode: 'paper_only', live_trading_authorized: false,
        kill_switch: { ingestion_enabled: false, paper_execution_state: 'halted' },
        daily_loss_gate: { state: 'clear' },
        open_positions: [{ symbol: 'bad symbol!', quantity: '1', average_cost: '1' }],
      },
    },
    '/admin/network/status': {
      ingestion_enabled: false, live_trading_authorized: false,
      outbox: {
        configured: true, available: true, pending: 0, rejected: 1, delivered: 0,
        rejection_reasons: [{ reason: 'BAD REASON!', count: 1 }],
      },
      peer_health: {
        status: 'enrolled_registry', peer_count: 1, trusted_count: 1,
        public_untrusted_count: 0, nodes_truncated: false,
        nodes: [{ node_id: 'not-hex', trust_level: 'trusted',
          enrolled_at: '2026-11-08T12:00:00Z' }],
      },
    },
    '/admin/feeds/status': { adapters: [] },
    '/admin/paper/status': {
      initialized: true, mode: 'synthetic-paper-only', cash: '100',
      positions: [], fill_count: 1, pnl: { realized: '0' },
      marks_available: false, live_trading_authorized: false,
      recent_fills: [{ side: 'HOLD', symbol: 'BTC-USD', quantity: '1', price: '1' }],
    },
    '/admin/paper': {
      status: 'available', live_trading_authorized: false,
      kill_switch: { ingestion_enabled: false, paper_execution_state: 'halted' },
      risk_limits: { status: 'unavailable' }, marked_exposure: {},
      positions: [], open_orders: [], recent_orders: [],
      risk_flags: [{ kind: 'unknown_flag', message: 'something is wrong' }],
    },
    '/admin/risk/status': { flags: [] },
    '/admin/alerts': { active: [], acknowledged: [] },
    '/admin/audit': {
      schema: 'osiris.admin_audit_log.v1',
      storage: 'process_memory_bounded_1000',
      erase_audit: 'denied_for_all_roles', entries: [],
    },
    ...overrides,
  };
  vi.stubGlobal('fetch', vi.fn(async (input: unknown) => {
    const url = String(input);
    const key = Object.keys(bodies).sort((a, b) => b.length - a.length)
      .find(candidate => url.includes(candidate))!;
    return { status: 200, ok: true, text: async () => JSON.stringify(bodies[key]) };
  }));
}

it('admin: malformed rows render unavailable, never a fabricated empty state', async () => {
  adminFetch({});
  render(<AdminCentre />);
  fireEvent.change(screen.getByLabelText('Admin bearer token'),
    { target: { value: 'vtk-operator-7c1d55e0' } });
  fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
  expect(await screen.findByText('operator')).toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: 'network' }));
  expect(await screen.findByText('Node list unavailable.')).toBeInTheDocument();
  expect(screen.queryByText('No enrolled nodes.')).not.toBeInTheDocument();
  expect(screen.getByText('Rejection reasons unavailable.')).toBeInTheDocument();
  expect(screen.queryByText('No rejected messages.')).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: 'paper' }));
  expect(await screen.findByText('Recent fills unavailable.')).toBeInTheDocument();
  expect(screen.queryByText('No paper fills recorded.')).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: 'operations' }));
  expect(await screen.findByText('Open paper positions unavailable.'))
    .toBeInTheDocument();
  expect(screen.queryByText('No open paper positions.')).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: 'trading' }));
  expect(await screen.findByText(/Risk flags unavailable/)).toBeInTheDocument();
});
