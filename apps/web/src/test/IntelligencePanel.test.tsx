import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { IntelligencePanel } from '../IntelligencePanel';

const response = (data: unknown, status = 200) => ({ ok: status === 200, status, json: async () => data });

it('does not render an empty sentiment buffer as a zero score', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
    mode: 'research_only', execution_enabled: false,
    satellite: { telemetry_connected: false, arbitrage_verified: false },
    sentiment: { status: 'unavailable', market_feed: false, buffered_signals: 0, weighted_sentiment: null, forecast_verified: false },
  })));
  render(<IntelligencePanel/>);
  const panel = await screen.findByRole('region', { name: 'Research intelligence' });
  expect(panel).toHaveTextContent('Weighted sentiment: Unavailable');
  expect(panel).not.toHaveTextContent('0.000');
  expect(panel).toHaveTextContent('Forecast verification: Unavailable');
  expect(panel).toHaveTextContent('Latency arbitrage: Unavailable');
});

it('labels a submitted in-process score as not a market feed', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
    mode: 'research_only', execution_enabled: false,
    satellite: { telemetry_connected: false, arbitrage_verified: false },
    sentiment: { status: 'submitted_only', market_feed: false, source: 'user_submitted_signals', buffered_signals: 2, weighted_sentiment: -0.5, forecast_verified: false },
  })));
  render(<IntelligencePanel/>);
  expect(await screen.findByText(/-0.5000 \(in-process submissions, not a market feed\)/)).toBeInTheDocument();
});

it('withholds a numeric score that is not marked submitted-only', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
    mode: 'research_only', execution_enabled: false,
    satellite: { telemetry_connected: false, arbitrage_verified: false },
    sentiment: { buffered_signals: 2, weighted_sentiment: 0, forecast_verified: false },
  })));
  render(<IntelligencePanel/>);
  const panel = await screen.findByRole('region', { name: 'Research intelligence' });
  expect(panel).toHaveTextContent('Weighted sentiment: Unavailable');
  expect(panel).not.toHaveTextContent('0.0000');
});
