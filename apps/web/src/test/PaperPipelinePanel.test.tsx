import { act, render, screen } from '@testing-library/react';
import { expect, test, vi } from 'vitest';
import { PaperPipelinePanel } from '../PaperPipelinePanel';

const response = (body: unknown, ok = true) => ({ ok, json: async () => body });
const status = {
  mode: 'offline-paper', live_execution: false, live_trading_authorized: false,
  broker_order_submitted: false, feed: 'valid', proposal: 'approved', risk: 'pass', order: 'filled',
  instrument: 'BTC-USD', timestamp: '2026-11-11T00:00:00Z', source: 'coinbase',
  detail: 'Public market data; simulated paper fills. No broker orders.',
  cash: '899', positions: [{ symbol: 'BTC-USD', quantity: '1', average_cost: '101' }],
  pnl: { realized: '0', unrealized: '9', equity: '1009' }, fill_count: 1,
  reconciliation: { passed: true, breaks: [] },
};

test('renders authoritative execution accounting from one pipeline status response', async () => {
  const fetcher = vi.fn().mockResolvedValue(response(status));
  vi.stubGlobal('fetch', fetcher);
  render(<PaperPipelinePanel authorization="fixture-token" />);
  const ledger = await screen.findByRole('group', { name: 'Paper execution ledger' });
  expect(ledger).toHaveTextContent('Paper cash: 899');
  expect(ledger).toHaveTextContent('Paper fills: 1');
  expect(ledger).toHaveTextContent('Unrealized P&L: 9');
  expect(ledger).toHaveTextContent('Equity: 1009');
  expect(ledger).toHaveTextContent('BTC-USD: 1 units');
  expect(screen.getByText('Ledger reconciliation: PASS')).toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(fetcher.mock.calls[0][0]).toBe('/api/paper/pipeline/status');
  expect(fetcher.mock.calls[0][1].headers).toEqual({ Authorization: 'Bearer fixture-token' });
});

test('hides unverified accounting when reconciliation fails', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
    ...status, reconciliation: { passed: false, breaks: ['cash_mismatch'] },
  })));
  render(<PaperPipelinePanel authorization="fixture-token" />);
  expect(await screen.findByRole('alert')).toHaveTextContent('Ledger reconciliation: FAILED');
  expect(screen.queryByRole('group', { name: 'Paper execution ledger' })).not.toBeInTheDocument();
  expect(screen.queryByText(/Paper cash: 899/)).not.toBeInTheDocument();
});

test('missing marks are shown as unavailable rather than zero P&L', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
    ...status, pnl: { realized: '0', unrealized: null, equity: null },
  })));
  render(<PaperPipelinePanel authorization="fixture-token" />);
  const ledger = await screen.findByRole('group', { name: 'Paper execution ledger' });
  expect(ledger).toHaveTextContent('Unrealized P&L: Unavailable without fresh marks');
  expect(ledger).toHaveTextContent('Equity: Unavailable without fresh marks');
});

test('failed refresh removes previous balances and unmount aborts pending work', async () => {
  vi.useFakeTimers();
  const fetcher = vi.fn().mockResolvedValueOnce(response(status))
    .mockResolvedValueOnce(response({}, false))
    .mockImplementation(() => new Promise(() => {}));
  vi.stubGlobal('fetch', fetcher);
  const view = render(<PaperPipelinePanel authorization="fixture-token" />);
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(screen.getByRole('group', { name: 'Paper execution ledger' })).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(screen.getByRole('alert')).toHaveTextContent('Backend unavailable');
  expect(screen.queryByRole('group', { name: 'Paper execution ledger' })).not.toBeInTheDocument();
  // A third poll hangs; unmount must abort that pending request.
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(fetcher).toHaveBeenCalledTimes(3);
  view.unmount();
  expect(fetcher.mock.calls[2][1].signal.aborted).toBe(true);
});

test('rejects truthy non-boolean reconciliation and live flags instead of showing balances', async () => {
  for (const poisoned of [
    { ...status, reconciliation: { passed: 'false', breaks: [] } },
    { ...status, live_trading_authorized: true },
    { ...status, risk: 'pass ' },
    { ...status, cash: '899; DROP' },
  ]) {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response(poisoned)));
    const view = render(<PaperPipelinePanel authorization="fixture-token" />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Backend unavailable');
    expect(screen.queryByText(/Paper cash: 899/)).not.toBeInTheDocument();
    view.unmount();
  }
});

test('missing fill count is unavailable, never a fabricated zero', async () => {
  const { fill_count: _omitted, ...withoutCount } = status;
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response(withoutCount)));
  render(<PaperPipelinePanel authorization="fixture-token" />);
  const ledger = await screen.findByRole('group', { name: 'Paper execution ledger' });
  expect(ledger).toHaveTextContent('Paper fills: Unavailable');
});

test('without authorization it never fetches and shows no balances', () => {
  const fetcher = vi.fn().mockResolvedValue(response(status));
  vi.stubGlobal('fetch', fetcher);
  render(<PaperPipelinePanel />);
  expect(fetcher).not.toHaveBeenCalled();
  expect(screen.getByText(/Paper pipeline unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/Paper cash/)).not.toBeInTheDocument();
});

test('empty positions are distinct from unavailable accounting', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({ ...status, positions: [] })));
  render(<PaperPipelinePanel authorization="fixture-token" />);
  const ledger = await screen.findByRole('group', { name: 'Paper execution ledger' });
  expect(ledger).toHaveTextContent('No open paper positions recorded.');
  expect(screen.queryByText(/Verified paper accounting unavailable/)).not.toBeInTheDocument();
});
