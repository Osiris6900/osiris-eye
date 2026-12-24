import { useIntelligenceData } from './useIntelligenceData';

function submittedSentiment(data: NonNullable<ReturnType<typeof useIntelligenceData>['data']>): string | null {
  const sentiment = data.sentiment;
  if (data.execution_enabled !== false || data.live_trading_authorized !== false || data.mode !== 'research_only' || !sentiment) return null;
  if (sentiment.status !== undefined && sentiment.status !== 'submitted_only') return null;
  if (sentiment.market_feed !== undefined && sentiment.market_feed !== false) return null;
  // Observed-at must be a real timezone-stamped instant, not a label:
  // a future or unparseable stamp cannot support a current reading.
  const observed = typeof sentiment.timestamp === 'string'
    && /(?:Z|[+-]\d{2}:\d{2})$/.test(sentiment.timestamp)
    ? Date.parse(sentiment.timestamp) : NaN;
  if (sentiment.source !== 'user_submitted_signals'
      || !Number.isFinite(observed) || observed > Date.now() + 5000) return null;
  if (sentiment.forecast_verified !== false) return null;
  if (!Number.isSafeInteger(sentiment.buffered_signals) || sentiment.buffered_signals < 1) return null;
  const score = sentiment.weighted_sentiment;
  if (typeof score !== 'number' || !Number.isFinite(score) || Math.abs(score) > 1) return null;
  return score.toFixed(3);
}

export function IntelligencePanel({ authorization }: { authorization: string }) {
  const { data, error } = useIntelligenceData(authorization);
  const score = data ? submittedSentiment(data) : null;
  return <section className="panel" aria-label="Research intelligence" aria-busy={!data && !error}>
    <div className="panel-head"><h2>Research Intelligence</h2><small>SIMULATION · NO EXECUTION</small></div>
    {error === 'Access denied for this role.' ? <p role="alert">Access denied for this role.</p>
      : error ? <p role="alert">Intelligence data unavailable — API connection required.</p>
      : !data ? <p role="status">Loading research telemetry…</p>
      : !score ? <p>Research sentiment unavailable. An empty buffer is not a sentiment reading, and this overview is not a forecast.</p>
      : <div>
        <p>Source: {data.sentiment.source} · Observed: <time dateTime={data.sentiment.timestamp}>{data.sentiment.timestamp}</time> · in-process submissions, not a market feed</p>
        <p>Submitted sentiment signals: {data.sentiment.buffered_signals}</p>
        <p>Weighted sentiment: {score}</p>
        <p>Forecast verified: no</p>
        <p>Satellite telemetry: {data.satellite?.telemetry_connected === true ? 'Connected' : 'Unavailable'}</p>
        <p>Latency arbitrage: Unavailable</p>
        <p>Trading execution: disabled</p>
      </div>}
  </section>;
}
