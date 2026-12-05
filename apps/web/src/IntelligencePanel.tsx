import React from 'react';
import { useIntelligenceData } from './useIntelligenceData';

function submittedSentiment(data: NonNullable<ReturnType<typeof useIntelligenceData>['data']>): string | null {
  const sentiment = data.sentiment;
  if (!sentiment || sentiment.status !== 'submitted_only' || sentiment.market_feed !== false) return null;
  if (!Number.isSafeInteger(sentiment.buffered_signals) || sentiment.buffered_signals < 1) return null;
  const score = sentiment.weighted_sentiment;
  if (typeof score !== 'number' || !Number.isFinite(score) || Math.abs(score) > 1) return null;
  return score.toFixed(4);
}

export function IntelligencePanel() {
  const { data, error } = useIntelligenceData();
  const score = data ? submittedSentiment(data) : null;
  const submissions = data && Number.isSafeInteger(data.sentiment?.buffered_signals) && data.sentiment.buffered_signals >= 0
    ? String(data.sentiment.buffered_signals) : 'Unavailable';
  return <section className="panel" aria-label="Research intelligence">
    <div className="panel-head"><h2>Research Intelligence</h2><small>SIMULATION · NO EXECUTION</small></div>
    {error ? <p>Intelligence data unavailable — API connection required.</p>
      : !data ? <p>Loading research telemetry…</p>
      : <div>
        <p>Satellite telemetry: {data.satellite?.telemetry_connected === true ? 'Connected' : 'Unavailable'}</p>
        <p>Latency arbitrage: {data.satellite?.arbitrage_verified === true ? 'Research flag only; not an execution check' : 'Unavailable'}</p>
        <p>Submitted sentiment signals: {submissions}</p>
        <p>Weighted sentiment: {score ? `${score} (in-process submissions, not a market feed)` : 'Unavailable'}</p>
        <p>Forecast verification: Unavailable</p>
        <p>Trading execution: {data.execution_enabled === true ? 'Endpoint reported enabled; this panel submits no orders' : 'Disabled'}</p>
      </div>}
  </section>;
}
