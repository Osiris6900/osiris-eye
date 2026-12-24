import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { parseAngelTrade } from '../angel';
import { IntelligencePanel } from '../IntelligencePanel';
import { PaperPipelinePanel } from '../PaperPipelinePanel';
import { RbacGroupPanel } from '../RbacRoutePanels';
import { RequestTimeoutError, withRequestTimeout } from '../requestTimeout';
import { SecuritySetup } from '../SecuritySetup';
import { parseSystemsStatus, SystemsStatusPanel } from '../SystemsStatusPanel';
import { pollWhenVisible } from '../visibility';

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it('withRequestTimeout races a hung read and forwards parent aborts', async () => {
  vi.useFakeTimers();
  let signal: AbortSignal | undefined;
  const hung = withRequestTimeout(s => { signal = s; return new Promise<never>(() => {}); }, 1000);
  const assertion = expect(hung).rejects.toBeInstanceOf(RequestTimeoutError);
  await act(async () => { vi.advanceTimersByTime(1000); });
  await assertion;
  expect(signal?.aborted).toBe(true);

  const parent = new AbortController();
  const aborted = withRequestTimeout(() => new Promise<never>(() => {}), 60_000, parent.signal);
  const abortAssertion = expect(aborted).rejects.toThrow('Request aborted.');
  parent.abort();
  await abortAssertion;
  await expect(withRequestTimeout(async () => 'ok', 1000)).resolves.toBe('ok');
});

it('pollWhenVisible clamps bogus intervals instead of spinning', () => {
  vi.useFakeTimers();
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  const callback = vi.fn();
  const stop = pollWhenVisible(callback, 0);
  act(() => { vi.advanceTimersByTime(999); });
  expect(callback).not.toHaveBeenCalled();
  act(() => { vi.advanceTimersByTime(1); });
  expect(callback).toHaveBeenCalledTimes(1);
  stop();
  const stopNaN = pollWhenVisible(callback, Number.NaN);
  act(() => { vi.advanceTimersByTime(29_999); });
  expect(callback).toHaveBeenCalledTimes(1);
  act(() => { vi.advanceTimersByTime(1); });
  expect(callback).toHaveBeenCalledTimes(2);
  stopNaN();
});

it('angel trade frames reject coercible non-decimal price/quantity', () => {
  for (const frame of [
    { e: 'trade', s: 'BTCUSDT', p: true, q: '1' },
    { e: 'trade', s: 'BTCUSDT', p: '10', q: null },
    { e: 'trade', s: 'BTCUSDT', p: '10', q: [] },
    { e: 'trade', s: 'BTCUSDT', p: 10, q: '1' },
    { e: 'trade', s: 'BTCUSDT', p: '0x10', q: '1' },
    { e: 'trade', s: 'BTCUSDT', p: ' 10', q: '1' },
    { e: 'trade', s: 'BTCUSDT', p: '1e3', q: '1' },
    { e: 'trade', s: 'BTCUSDT', p: '', q: '1' },
  ]) {
    expect(parseAngelTrade(JSON.stringify(frame))).toBeNull();
  }
  expect(parseAngelTrade(JSON.stringify(
    { e: 'trade', s: 'BTCUSDT', p: '10.5', q: '0', T: Date.now() }))).toEqual({ price: 10.5, quantity: 0 });
});

function systemsPayload(overrides: Record<string, unknown> = {}) {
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

it('systems status rejects stale, duplicate and fabricated-health boards', () => {
  expect(parseSystemsStatus(systemsPayload())).not.toBeNull();
  expect(parseSystemsStatus(systemsPayload({ schema: 'other' }))).toBeNull();
  expect(parseSystemsStatus(systemsPayload({
    generated_at: new Date(Date.now() - 600_000).toISOString(),
  }))).toBeNull();
  expect(parseSystemsStatus(systemsPayload({
    generated_at: new Date(Date.now() + 600_000).toISOString(),
  }))).toBeNull();
  const dup = systemsPayload();
  dup.systems[1] = { ...dup.systems[1], id: 'system_0' };
  expect(parseSystemsStatus(dup)).toBeNull();
  const fabricated = systemsPayload();
  fabricated.systems[1] = { ...fabricated.systems[1], health: 'healthy' };
  expect(parseSystemsStatus(fabricated)).toBeNull();
  const inconsistent = systemsPayload();
  inconsistent.systems[0] = { ...inconsistent.systems[0], health: 'unknown' };
  expect(parseSystemsStatus(inconsistent)).toBeNull();
});

it('systems table headers carry column scope', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
    { ok: true, status: 200, json: async () => systemsPayload() }));
  render(<SystemsStatusPanel authorization="<redacted>" />);
  expect(await screen.findByText(/70 systems registered/)).toBeInTheDocument();
  for (const name of ['System', 'Status', 'Health', 'Last run']) {
    expect(screen.getByRole('columnheader', { name })).toHaveAttribute('scope', 'col');
  }
});

it('intelligence poll never overlaps and a hung fetch fails closed', async () => {
  vi.useFakeTimers();
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  const fetcher = vi.fn(() => new Promise(() => {}));
  vi.stubGlobal('fetch', fetcher);
  render(<IntelligencePanel authorization="<redacted>" />);
  expect(fetcher).toHaveBeenCalledTimes(1);
  // Visibility return would normally refresh immediately; the
  // in-flight guard must keep it to the one outstanding request.
  act(() => { document.dispatchEvent(new Event('visibilitychange')); });
  expect(fetcher).toHaveBeenCalledTimes(1);
  await act(async () => { vi.advanceTimersByTime(12_000); });
  expect(screen.getByRole('alert')).toHaveTextContent('Intelligence data unavailable');
});

it('paper pipeline hung fetch times out instead of freezing stale state', async () => {
  vi.useFakeTimers();
  const fetcher = vi.fn(() => new Promise(() => {}));
  vi.stubGlobal('fetch', fetcher);
  render(<PaperPipelinePanel authorization="<redacted>" />);
  await act(async () => { vi.advanceTimersByTime(12_000); });
  expect(screen.getByRole('alert'))
    .toHaveTextContent('Backend unavailable or authorization required');
  expect(screen.getByText(/Verified paper accounting unavailable/)).toBeInTheDocument();
});

it('security setup hung auth request times out and re-enables controls', async () => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  render(<SecuritySetup authorization="<redacted>" onAuthorization={() => {}} />);
  fireEvent.click(screen.getByRole('button', { name: 'Enroll authenticator' }));
  expect(screen.getByRole('button', { name: 'Enroll authenticator' })).toBeDisabled();
  await act(async () => { vi.advanceTimersByTime(15_000); });
  expect(screen.getByRole('alert')).toHaveTextContent('Authentication request timed out');
  expect(screen.getByRole('button', { name: 'Enroll authenticator' })).toBeEnabled();
});

it('rbac refresh is disabled while a route group is loading', () => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  render(<RbacGroupPanel group="market" authorization="<redacted>" />);
  expect(screen.getByRole('button', { name: /Refresh Market data routes/ })).toBeDisabled();
});
