import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { IntelligencePanel } from '../IntelligencePanel';

function overview(sentiment: Record<string, unknown>, extra: Record<string, unknown> = {}) {
  return {
    mode: 'research_only',
    execution_enabled: false,
    live_trading_authorized: false,
    satellite: { telemetry_connected: false, arbitrage_verified: false },
    sentiment: {
      status: 'submitted_only', market_feed: false, buffered_signals: 2,
      weighted_sentiment: 0.25, forecast_verified: false,
      source: 'user_submitted_signals', timestamp: new Date().toISOString(),
      ...sentiment,
    },
    ...extra,
  };
}
const ok = (data: unknown) => ({ ok: true, status: 200, json: async () => data });
const renderWith = (data: unknown) => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(data)));
  render(<IntelligencePanel authorization="<redacted>"/>);
};

it('withholds a stale sentiment reading stamped long before the poll', async () => {
  renderWith(overview({ timestamp: new Date(Date.now() - 10 * 60_000).toISOString() }));
  expect(await screen.findByText(/Research sentiment unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/0\.250/)).not.toBeInTheDocument();
});

it('withholds an unbounded buffered-signal count the backend cannot hold', async () => {
  renderWith(overview({ buffered_signals: 10_001 }));
  expect(await screen.findByText(/Research sentiment unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/10001/)).not.toBeInTheDocument();
});

it('withholds a non-ISO timestamp that merely ends in Z', async () => {
  renderWith(overview({ timestamp: `${new Date().toUTCString()}Z` }));
  expect(await screen.findByText(/Research sentiment unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/0\.250/)).not.toBeInTheDocument();
});

it('withholds an impossible calendar date instead of normalising it', async () => {
  const now = new Date();
  const feb30 = `${now.getUTCFullYear()}-02-30T${now.toISOString().slice(11, 19)}Z`;
  renderWith(overview({ timestamp: feb30 }));
  expect(await screen.findByText(/Research sentiment unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/0\.250/)).not.toBeInTheDocument();
});

it('does not claim satellite connected alongside a verified-arbitrage claim', async () => {
  renderWith(overview({}, {
    satellite: { telemetry_connected: true, arbitrage_verified: true },
  }));
  expect(await screen.findByText(/Satellite telemetry: Unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/Satellite telemetry: Connected/)).not.toBeInTheDocument();
});

it('announces the unavailable state to assistive technology', async () => {
  renderWith(overview({ buffered_signals: 0, weighted_sentiment: null }));
  const notice = await screen.findByText(/Research sentiment unavailable/);
  expect(notice).toHaveAttribute('role', 'status');
});
