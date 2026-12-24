import { act, fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { parseAngelTrade } from '../angel';
import { amount, authorizationHeader } from '../dashboardData';
import LiveCryptoTape from '../LiveCryptoTape';
import MarketMechanics from '../MarketMechanics';
import { ResearchWorkspace } from '../ResearchWorkspace';
import { RequestTimeoutError, withRequestTimeout } from '../requestTimeout';
import { SecuritySetup } from '../SecuritySetup';
import { pollWhenVisible } from '../visibility';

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

it('crypto tape rejects non-decimal, oversized and absurd-change ticks', () => {
  vi.useFakeTimers();
  Socket.instances = [];
  vi.stubGlobal('WebSocket', Socket);
  render(<LiveCryptoTape />);
  const socket = Socket.instances[0];
  const tick = (overrides = {}) => ({ s: 'BTCUSDT', c: '68000.5', P: '2.5', E: Date.now(), ...overrides });
  act(() => {
    socket.onopen?.();
    for (const bad of [{ c: '0x10' }, { c: '1e3' }, { c: ' 68000.5 ' }, { P: '+2.5' },
      { P: '100001' }, { P: '-100001' }, { c: '9'.repeat(40) }]) socket.message(tick(bad));
    socket.onmessage?.({ data: 'x'.repeat(9000) });
  });
  expect(screen.getByRole('status')).toHaveTextContent('WAITING FOR FRESH TICKS');
  act(() => socket.message(tick({ P: '-2.5' })));
  expect(screen.getByRole('status')).toHaveTextContent('LIVE TICKS');
  expect(screen.getByText('-2.50%')).toBeInTheDocument();
});

it('angel frames are size-bounded', () => {
  const frame = JSON.stringify({ e: 'trade', s: 'BTCUSDT', p: '10', q: '1', pad: 'x'.repeat(9000) });
  expect(parseAngelTrade(frame)).toBeNull();
});

it('withRequestTimeout sanitizes bogus deadlines and never runs pre-aborted work', async () => {
  vi.useFakeTimers();
  const run = vi.fn(async () => 'ok');
  const parent = new AbortController();
  parent.abort();
  await expect(withRequestTimeout(run, 1000, parent.signal)).rejects.toThrow('Request aborted.');
  expect(run).not.toHaveBeenCalled();
  // NaN deadline falls back instead of aborting a healthy request at once.
  await expect(withRequestTimeout(async () => 'ok', Number.NaN)).resolves.toBe('ok');
  await expect(withRequestTimeout(async () => 'ok', -5)).resolves.toBe('ok');
  // Synchronous throw rejects cleanly.
  await expect(withRequestTimeout(() => { throw new Error('boom'); }, 1000)).rejects.toThrow('boom');
  // Absurd deadline is capped, not an immediate-overflow abort nor forever.
  const hung = withRequestTimeout(() => new Promise<never>(() => {}), 10 ** 12);
  const assertion = expect(hung).rejects.toBeInstanceOf(RequestTimeoutError);
  await act(async () => { vi.advanceTimersByTime(300_000); });
  await assertion;
});

it('pollWhenVisible caps overflow-sized intervals', () => {
  vi.useFakeTimers();
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  const callback = vi.fn();
  const stop = pollWhenVisible(callback, 10 ** 12);
  act(() => { vi.advanceTimersByTime(299_999); });
  expect(callback).not.toHaveBeenCalled();
  act(() => { vi.advanceTimersByTime(1); });
  expect(callback).toHaveBeenCalledTimes(1);
  stop();
});

it('amount bounds the exponent and authorizationHeader rejects smuggled credentials', () => {
  expect(amount('123.45')).toBe('123.45');
  expect(amount('1.5e-8')).toBe('1.5e-8');
  expect(amount('1e9999')).toBe('Unavailable');
  expect(amount('1e-9999')).toBe('Unavailable');
  expect(authorizationHeader('token-1')).toBe('Bearer token-1');
  expect(authorizationHeader('Session abc')).toBe('Session abc');
  for (const bad of ['', '  ', 'a b', 'Bearer a b', 'tok\nen', 'Bearer ', 'x'.repeat(5000)]) {
    expect(() => authorizationHeader(bad)).toThrow('Invalid authorization.');
  }
});

it('research inputs bound cost, returns, paste size and experiment id', () => {
  const fetch = vi.fn(); vi.stubGlobal('fetch', fetch);
  function Workspace() {
    const [authorization, setAuthorization] = useState('');
    return <ResearchWorkspace page="Strategy Lab" authorization={authorization}
      onAuthorization={setAuthorization} />;
  }
  render(<Workspace />);
  fireEvent.change(screen.getByLabelText('Turnover cost (basis points)'), { target: { value: '999999' } });
  fireEvent.click(screen.getByRole('button', { name: 'Submit for independent review' }));
  expect(screen.getByRole('alert')).toHaveTextContent('aligned finite arrays');
  fireEvent.change(screen.getByLabelText('Turnover cost (basis points)'), { target: { value: '10' } });
  fireEvent.change(screen.getByLabelText('Asset returns (JSON array)'),
    { target: { value: '[0, 500, 0, 0]' } });
  fireEvent.click(screen.getByRole('button', { name: 'Submit for independent review' }));
  expect(screen.getByRole('alert')).toHaveTextContent('aligned finite arrays');
  fireEvent.change(screen.getByLabelText('Asset returns (JSON array)'),
    { target: { value: '[0, 0.01, -0.02, 0.005]' } });
  fireEvent.change(screen.getByLabelText('Experiment ID'), { target: { value: 'bad id!' } });
  fireEvent.click(screen.getByRole('button', { name: 'Submit for independent review' }));
  expect(screen.getByRole('alert')).toHaveTextContent('Experiment ID');
  expect(fetch).not.toHaveBeenCalled();
});

it('security setup rejects a null auth body and clears a failed code', async () => {
  const fetch = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => null });
  vi.stubGlobal('fetch', fetch);
  function Security() {
    const [authorization, setAuthorization] = useState('Bearer admin-token');
    return <SecuritySetup authorization={authorization} onAuthorization={setAuthorization} />;
  }
  render(<Security />);
  fireEvent.change(screen.getByLabelText('Authenticator code'), { target: { value: '123456' } });
  fireEvent.click(screen.getByRole('button', { name: 'Start MFA session' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Invalid authentication response.');
  expect(screen.getByLabelText('Authenticator code')).toHaveValue('');
});

it('market mechanics rejects duplicate/oversized catalogs and strips a Bearer prefix', async () => {
  const module = { id: 'gex', name: 'Dealer GEX', endpoint: '/research/market-mechanics/dealer-gex',
    evidence_strength: 'mechanical', mechanism: 'Signed dealer exposure',
    limitations: ['Synthetic input'], sample_input: { positions: [] } };
  const response = (body: unknown, status = 200) => ({ ok: status < 400, status, json: async () => body });
  const fetch = vi.fn()
    .mockResolvedValueOnce(response({ modules: [module, module] }))
    .mockResolvedValueOnce(response({ modules: [module] }));
  vi.stubGlobal('fetch', fetch);
  render(<MarketMechanics />);
  expect(await screen.findByRole('alert')).toHaveTextContent('invalid market mechanics catalog');
  fireEvent.click(screen.getByText('API access · optional bearer token'));
  fireEvent.change(screen.getByLabelText('Token for a protected research API'),
    { target: { value: 'Bearer test-token' } });
  fireEvent.click(screen.getByRole('button', { name: 'Apply & load catalog' }));
  expect(await screen.findByLabelText('Scenario input · editable JSON')).toBeInTheDocument();
  expect(fetch.mock.calls[1][1].headers.Authorization).toBe('Bearer test-token');
});
