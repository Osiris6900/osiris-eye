import { act, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import LiveCryptoTape from '../LiveCryptoTape';
import {
  connectionDefaults,
  keylessProviders,
  parseConnectionPreferences,
} from '../connectionPreferences';
import { RequestTimeoutError, withRequestTimeout } from '../requestTimeout';

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

class Socket {
  static instances: Socket[] = [];
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  close = vi.fn(() => this.onclose?.());
  constructor(public url: string) { Socket.instances.push(this); }
  message(data: unknown) { this.onmessage?.({ data: JSON.stringify({ data }) }); }
}
const tick = (overrides = {}) => ({ s: 'BTCUSDT', c: '68000.5', P: '2.5', E: Date.now(), ...overrides });

beforeEach(() => { Socket.instances = []; });

it('stale socket frames/errors/closes cannot race the replacement socket', () => {
  vi.useFakeTimers();
  vi.stubGlobal('WebSocket', Socket);
  render(<LiveCryptoTape />);
  const stale = Socket.instances[0];
  act(() => { stale.onopen?.(); stale.message(tick()); });
  expect(screen.getByRole('status')).toHaveTextContent('LIVE TICKS');
  // Watchdog closes the silent socket; reconnect creates a replacement.
  act(() => { vi.advanceTimersByTime(30_000); });
  act(() => { vi.advanceTimersByTime(2_000); });
  expect(Socket.instances).toHaveLength(2);
  const current = Socket.instances[1];
  act(() => { current.onopen?.(); current.message(tick({ c: '69000.5' })); });
  expect(within(screen.getByLabelText('BTCUSDT')).getByText('69,000.50')).toBeInTheDocument();
  // Late events from the superseded socket: a fabricated price, an
  // error, and a duplicate close must all be ignored — no overwrite,
  // no RECONNECTING flap, no third socket from a leaked retry timer.
  act(() => {
    stale.message(tick({ c: '1.5' }));
    stale.onerror?.();
    stale.onclose?.();
    stale.onclose?.();
  });
  expect(screen.getByRole('status')).toHaveTextContent('LIVE TICKS');
  expect(within(screen.getByLabelText('BTCUSDT')).getByText('69,000.50')).toBeInTheDocument();
  act(() => { vi.advanceTimersByTime(10_000); });
  expect(Socket.instances).toHaveLength(2);
  expect(screen.getByRole('status')).toHaveTextContent('LIVE TICKS');
});

it('duplicate close on the current socket schedules exactly one reconnect', () => {
  vi.useFakeTimers();
  vi.stubGlobal('WebSocket', Socket);
  render(<LiveCryptoTape />);
  const socket = Socket.instances[0];
  act(() => { socket.onclose?.(); socket.onclose?.(); socket.onerror?.(); });
  act(() => { vi.advanceTimersByTime(60_000); });
  // One reconnect at +2s, then its watchdog (30s) closes it and one
  // more reconnect follows — never two sockets from one failure.
  expect(Socket.instances.length).toBeLessThanOrEqual(3);
});

it('connection preferences are copied, read once, and defaults are frozen', () => {
  const input = { mode: 'ghost', data_provider: 'coinbase-public', broker: 'none' };
  const parsed = parseConnectionPreferences(input);
  expect(parsed).toEqual(input);
  expect(parsed).not.toBe(input);
  // Mutating either side after validation must not rewrite the other
  // into an unvalidated mode/broker pair.
  input.mode = 'broker'; input.broker = 'alpaca-paper';
  expect(parsed).toEqual({ mode: 'ghost', data_provider: 'coinbase-public', broker: 'none' });
  parsed.mode = 'broker';
  expect(input.mode).toBe('broker');
  expect(parseConnectionPreferences({ ...connectionDefaults })).toEqual(connectionDefaults);

  // A getter that changes its answer between check and use is read once.
  let reads = 0;
  const tricky = {
    get mode() { reads += 1; return reads === 1 ? 'ghost' : 'broker'; },
    data_provider: 'coinbase-public',
    broker: 'none',
  };
  expect(parseConnectionPreferences(tricky).mode).toBe('ghost');

  expect(Object.isFrozen(connectionDefaults)).toBe(true);
  expect(Object.isFrozen(keylessProviders)).toBe(true);
  expect(() => {
    (connectionDefaults as { mode: string }).mode = 'broker';
  }).toThrow();
  expect(connectionDefaults.mode).toBe('ghost');
  expect(connectionDefaults.broker).toBe('none');
});

it('tiny or fractional request deadlines fall back instead of aborting healthy work', async () => {
  vi.useFakeTimers();
  // Resolves after 50ms: a 0.001ms deadline (clamped to ~1ms by
  // setTimeout) would have aborted it; the fallback must not.
  const slow = withRequestTimeout(
    () => new Promise<string>(resolve => setTimeout(() => resolve('ok'), 50)), 0.001);
  await act(async () => { vi.advanceTimersByTime(50); });
  await expect(slow).resolves.toBe('ok');
  const fractional = withRequestTimeout(
    () => new Promise<string>(resolve => setTimeout(() => resolve('ok'), 50)), 99.5);
  await act(async () => { vi.advanceTimersByTime(50); });
  await expect(fractional).resolves.toBe('ok');
  // The 100ms floor itself is honoured as a real deadline.
  const hung = withRequestTimeout(() => new Promise<never>(() => {}), 100);
  const assertion = expect(hung).rejects.toBeInstanceOf(RequestTimeoutError);
  await act(async () => { vi.advanceTimersByTime(100); });
  await assertion;
});
