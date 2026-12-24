import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { formatAngelPrice, parseAngelTrade } from '../angel';
import { amount } from '../dashboardData';
import MarketMechanics from '../MarketMechanics';
import { parsePaperPipelineStatus } from '../PaperPipelinePanel';
import { canonicalPaperSignalMessage, PAPER_SIGNAL_SCHEMA } from '../paperSignal';
import { SourceViews } from '../SourceViews';

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); document.body.innerHTML = ''; });

describe('slice-D fail-closed (paper-only)', () => {
  it('angel: fabricated magnitudes rejected, invalid price never formatted', () => {
    const now = Date.now();
    for (const frame of [
      { e: 'trade', s: 'BTCUSDT', p: '99999999999999999999', q: '1', T: now },
      { e: 'trade', s: 'BTCUSDT', p: '100', q: '99999999999999999999', T: now },
    ]) expect(parseAngelTrade(JSON.stringify(frame), now)).toBeNull();
    expect(parseAngelTrade(JSON.stringify(
      { e: 'trade', s: 'BTCUSDT', p: '100', q: '1', T: now }), now))
      .toEqual({ price: 100, quantity: 1 });
    for (const bad of [NaN, Infinity, 0, -1, 1e16]) expect(formatAngelPrice(bad)).toBe('—');
  });

  it('angel: silent socket reconnects; open alone does not reset backoff', async () => {
    vi.useFakeTimers();
    document.body.innerHTML =
      '<strong id="price">—</strong><span id="connection"></span><span id="dot"></span><span id="age"></span>';
    const instances: Array<Record<string, unknown>> = [];
    class FakeSocket {
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      onerror: (() => void) | null = null;
      onclose: (() => void) | null = null;
      close = vi.fn(() => { this.onclose?.(); });
      constructor() { instances.push(this as unknown as Record<string, unknown>); }
    }
    vi.stubGlobal('WebSocket', FakeSocket);
    vi.resetModules();
    await import('../angel');
    expect(instances).toHaveLength(1);
    // No open, no trade for 15s: watchdog closes, reconnect after 1.5s.
    await act(async () => { vi.advanceTimersByTime(15_000); });
    expect(instances[0].close).toHaveBeenCalled();
    await act(async () => { vi.advanceTimersByTime(1_500); });
    expect(instances).toHaveLength(2);
    // Flapping: open then drop without a valid trade keeps backoff
    // growing (next retry 3s, not reset to 1.5s).
    const second = instances[1] as unknown as FakeSocket;
    second.onopen?.();
    second.close();
    await act(async () => { vi.advanceTimersByTime(1_500); });
    expect(instances).toHaveLength(2);
    await act(async () => { vi.advanceTimersByTime(1_500); });
    expect(instances).toHaveLength(3);
    // A valid trade resets backoff to 1.5s.
    const third = instances[2] as unknown as FakeSocket;
    third.onopen?.();
    third.onmessage?.({ data: JSON.stringify(
      { e: 'trade', s: 'BTCUSDT', p: '100', q: '1', T: Date.now() }) });
    third.close();
    await act(async () => { vi.advanceTimersByTime(1_500); });
    expect(instances).toHaveLength(4);
  });

  it('amount: magnitude bounded, not just exponent spelling', () => {
    expect(amount('123.45')).toBe('123.45');
    expect(amount('0')).toBe('0');
    expect(amount('0.000000000000000001')).toBe('0.000000000000000001');
    for (const bad of ['9'.repeat(300), '1e100', '2000000000000000',
      '1e-100', `0.${'0'.repeat(200)}1`]) {
      expect(amount(bad)).toBe('Unavailable');
    }
  });

  it('market mechanics: control/non-ASCII token never becomes a header', async () => {
    const module = { id: 'gex', name: 'Dealer GEX', endpoint: '/research/market-mechanics/dealer-gex',
      evidence_strength: 'mechanical', mechanism: 'Signed dealer exposure',
      limitations: ['Synthetic input'], sample_input: { positions: [] } };
    const fetcher = vi.fn().mockResolvedValue(
      { ok: true, status: 200, json: async () => ({ modules: [module] }) });
    vi.stubGlobal('fetch', fetcher);
    render(<MarketMechanics />);
    await screen.findByRole('button', { name: 'Run diagnostic' });
    fireEvent.change(screen.getByLabelText('Token for a protected research API'),
      { target: { value: 'tok\u0001en-\u00e9' } });
    fireEvent.click(screen.getByRole('button', { name: 'Apply & load catalog' }));
    await screen.findByRole('button', { name: 'Run diagnostic' });
    expect(fetcher.mock.calls.length).toBeGreaterThan(1);
    for (const call of fetcher.mock.calls) {
      expect(call[1].headers.Authorization).toBeUndefined();
    }
  });

  it('paper pipeline: filled behind blocked risk / stale feed rejected whole', () => {
    const status = {
      mode: 'offline-paper', live_execution: false, live_trading_authorized: false,
      broker_order_submitted: false, feed: 'valid', proposal: 'approved',
      risk: 'pass', order: 'filled', instrument: 'BTC-USD',
      timestamp: '2026-11-11T00:00:00Z',
      cash: '899', positions: [{ symbol: 'BTC-USD', quantity: '1', average_cost: '101' }],
      pnl: { realized: '0', unrealized: '9', equity: '1009' }, fill_count: 1,
      reconciliation: { passed: true, breaks: [] },
    };
    expect(parsePaperPipelineStatus(status).order).toBe('filled');
    for (const poisoned of [
      { ...status, risk: 'blocked' },
      { ...status, feed: 'stale' },
      { ...status, proposal: 'rejected' },
      { ...status, order: 'pending', risk: 'halted' },
      { ...status, intent: { side: 'buy', quantity: 1e100, reference_price: 100 } },
      { ...status, positions: [{ symbol: 'BTC-USD', quantity: '1', average_cost: '-101' }] },
      { ...status, positions: [{ symbol: 'BTC-USD', quantity: '1', average_cost: '0' }] },
      { ...status, valuation_as_of: 'fresh' },
    ]) expect(() => parsePaperPipelineStatus(poisoned)).toThrow('invalid status');
    // No order behind a blocked gate is a coherent status.
    expect(parsePaperPipelineStatus(
      { ...status, order: 'none', risk: 'blocked' }).order).toBe('none');
  });

  it('source views: impossible expiry date and control-char labels rejected', async () => {
    const record = (expiry: string, title = 'Fixture') => ({
      kind: 'options', entity: 'NIFTY', status: 'available',
      as_of: new Date().toISOString(), live_execution: false,
      records: [{ id: 'fixture', kind: 'options', entity: 'NIFTY',
        source: 'offline-fixture', source_mode: 'synthetic', live_execution: false,
        event_time: new Date(Date.now() - 1000).toISOString(),
        available_at: new Date().toISOString(), rights_reference: 'offline-only',
        record_sha256: 'a'.repeat(64),
        payload: { underlying: title, expiry, currency: 'INR',
          contracts: [{ symbol: 'FIXTURE-CALL', option_type: 'CALL' }] } }],
    });
    for (const body of [record('2026-02-31'), record('2026-11-19', 'NIF\u0007TY')]) {
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => body }));
      const view = render(<SourceViews kind="options" authorization="fixture-token" />);
      fireEvent.click(screen.getByRole('button', { name: 'Load option snapshots' }));
      expect(await screen.findByRole('alert')).toHaveTextContent('Invalid source snapshot');
      expect(screen.queryByText('FIXTURE-CALL')).not.toBeInTheDocument();
      view.unmount();
    }
  });

  it('paper signal: getter cannot change fields between validate and canonicalize', () => {
    let reads = 0;
    const fields = {
      schema: PAPER_SIGNAL_SCHEMA, peer_id: 'peer-1', instrument: 'BTC-USD',
      observed_at: 1_700_000_000, signal: 0.5, quantity: 1,
      get price() { reads += 1; return reads === 1 ? 100 : 1e100; },
    };
    // Snapshot reads price once (100): canonical form uses the
    // validated value, never the getter's second answer.
    expect(canonicalPaperSignalMessage(fields as never)).toContain('|100.00000000|');
    expect(reads).toBe(1);
    let peerReads = 0;
    const separator = {
      schema: PAPER_SIGNAL_SCHEMA, instrument: 'BTC-USD',
      observed_at: 1_700_000_000, price: 100, signal: 0.5, quantity: 1,
      get peer_id() { peerReads += 1; return peerReads === 1 ? 'peer-1' : 'peer|evil'; },
    };
    const message = canonicalPaperSignalMessage(separator as never);
    expect(message.split('|')).toHaveLength(9);
    expect(message).not.toContain('evil');
  });
});
