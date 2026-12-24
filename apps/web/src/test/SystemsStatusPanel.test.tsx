import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { parseSystemsStatus, SystemsStatusPanel } from '../SystemsStatusPanel';

function payload(overrides: Record<string, unknown> = {}) {
  const systems = Array.from({ length: 70 }, (_, i) => ({
    id: `system_${i}`, name: `System ${i}`, status: 'foundation',
    health: i === 0 ? 'healthy' : 'unknown',
    last_run: i === 0 ? new Date().toISOString() : null,
  }));
  return {
    schema: 'osiris.systems_status.v1',
    expected_systems: 70, total_systems: 70, coverage_met: true,
    generated_at: new Date().toISOString(), systems,
    mode: 'paper_only', execution_enabled: false,
    live_trading_authorized: false, ...overrides,
  };
}
const ok = (data: unknown) => ({ ok: true, status: 200, json: async () => data });

it('renders 70 systems with unknown health kept honest', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(payload())));
  render(<SystemsStatusPanel authorization="analyst-token"/>);
  expect(await screen.findByText(/70 systems registered \(expected 70\)/)).toBeInTheDocument();
  expect(screen.getByText(/69 systems have no run recorded/)).toBeInTheDocument();
  expect(screen.getByText('System 0')).toBeInTheDocument();
  expect(screen.getAllByText('Unavailable').length).toBe(69);
});

it('rejects snapshots that claim live trading or miss coverage', () => {
  expect(parseSystemsStatus(payload({ live_trading_authorized: true }))).toBeNull();
  expect(parseSystemsStatus(payload({ coverage_met: false }))).toBeNull();
  expect(parseSystemsStatus(payload({ total_systems: 69 }))).toBeNull();
  expect(parseSystemsStatus(payload({ systems: [] }))).toBeNull();
});

it('shows access denied for a viewer role', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
    { ok: false, status: 403, json: async () => ({}) }));
  render(<SystemsStatusPanel authorization="viewer-token"/>);
  expect(await screen.findByText('Access denied for this role.')).toBeInTheDocument();
});
