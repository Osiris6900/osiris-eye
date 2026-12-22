import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { IntelligencePanel } from '../IntelligencePanel';

function overview(sentiment: Record<string, unknown>) {
  return {
    mode: 'research_only',
    execution_enabled: false,
    live_trading_authorized: false,
    satellite: { telemetry_connected: false, arbitrage_verified: false },
    sentiment,
  };
}
const ok = (data: unknown) => ({ ok: true, status: 200, json: async () => data });

it('does not present an empty sentiment buffer as a reading', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(overview({
    buffered_signals: 0, weighted_sentiment: 0, forecast_verified: false,
    source: 'user_submitted_signals', timestamp: new Date().toISOString(),
  }))));
  render(<IntelligencePanel authorization="fixture-analyst-token"/>);
  expect(await screen.findByText(/Research sentiment unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/0\.000/)).not.toBeInTheDocument();
});

it('does not render a null score from an unavailable buffer', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(overview({
    status: 'unavailable', market_feed: false, buffered_signals: 0, weighted_sentiment: null,
    forecast_verified: false, source: 'user_submitted_signals', timestamp: new Date().toISOString(),
  }))));
  render(<IntelligencePanel authorization="fixture-analyst-token"/>);
  expect(await screen.findByText(/Research sentiment unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/0\.000/)).not.toBeInTheDocument();
});

it('labels a submitted research sentiment and keeps execution disabled', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(overview({
    status: 'submitted_only', market_feed: false, buffered_signals: 2, weighted_sentiment: 0.25,
    forecast_verified: false, source: 'user_submitted_signals', timestamp: '2026-11-28T15:00:00+00:00',
  }))));
  render(<IntelligencePanel authorization="fixture-analyst-token"/>);
  expect(await screen.findByText(/user_submitted_signals/)).toBeInTheDocument();
  expect(screen.getByText(/in-process submissions, not a market feed/)).toBeInTheDocument();
  expect(screen.getByText(/Weighted sentiment: 0\.250/)).toBeInTheDocument();
  expect(screen.getByText(/Forecast verified: no/)).toBeInTheDocument();
  expect(screen.getByText(/Trading execution: disabled/)).toBeInTheDocument();
});

it('withholds a numeric score that is not a submitted research signal', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(overview({
    buffered_signals: 2, weighted_sentiment: 0, forecast_verified: false,
  }))));
  render(<IntelligencePanel authorization="fixture-analyst-token"/>);
  expect(await screen.findByText(/Research sentiment unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/0\.000/)).not.toBeInTheDocument();
});

it('never fetches sentiment without dashboard authorization', () => {
  const fetcher = vi.fn();
  vi.stubGlobal('fetch', fetcher);
  render(<IntelligencePanel authorization=""/>);
  expect(fetcher).not.toHaveBeenCalled();
});

it('sends the dashboard authorization and surfaces a viewer denial', async () => {
  const fetcher = vi.fn().mockResolvedValue({ ok: false, status: 403, json: async () => ({}) });
  vi.stubGlobal('fetch', fetcher);
  render(<IntelligencePanel authorization="fixture-viewer-token"/>);
  expect(await screen.findByText('Access denied for this role.')).toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledWith(
    '/api/v1/intelligence/dashboard/intelligence-overview',
    expect.objectContaining({
      headers: { Authorization: 'Bearer fixture-viewer-token' }, cache: 'no-store',
    }));
  expect(screen.queryByText(/Weighted sentiment/)).not.toBeInTheDocument();
});

it('withholds sentiment when live trading is claimed authorized', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok({
    ...overview({
      status: 'submitted_only', market_feed: false, buffered_signals: 2,
      weighted_sentiment: 0.25, forecast_verified: false,
      source: 'user_submitted_signals', timestamp: '2026-11-28T15:00:00+00:00',
    }),
    live_trading_authorized: true,
  })));
  render(<IntelligencePanel authorization="fixture-analyst-token"/>);
  expect(await screen.findByText(/Research sentiment unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/0\.250/)).not.toBeInTheDocument();
});
