import { useIntelligenceData } from './useIntelligenceData';

// The backend stamps the summary at generation time and this panel
// polls every 15s, so a reading older than two minutes is a stale
// replay, not a current one. Its signal buffer is capped at 10,000
// (SentimentResearch capacity), so a larger count cannot be real.
const MAX_SENTIMENT_AGE_MS = 120_000;
const MAX_BUFFERED_SIGNALS = 10_000;
const ISO_TIMESTAMP = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$/;

function observedAt(timestamp: unknown): number {
  if (typeof timestamp !== 'string') return NaN;
  const parts = ISO_TIMESTAMP.exec(timestamp);
  if (!parts) return NaN;
  const [, year, month, day, hour, minute, second] = parts.map(Number);
  // Date.parse normalises impossible dates (Feb 30 becomes Mar 2);
  // round-trip the calendar fields so only real instants pass.
  const probe = new Date(Date.UTC(year, month - 1, day, hour, minute, second));
  if (probe.getUTCFullYear() !== year || probe.getUTCMonth() !== month - 1
      || probe.getUTCDate() !== day || probe.getUTCHours() !== hour
      || probe.getUTCMinutes() !== minute || probe.getUTCSeconds() !== second) return NaN;
  return Date.parse(timestamp);
}

function submittedSentiment(data: NonNullable<ReturnType<typeof useIntelligenceData>['data']>): string | null {
  const sentiment = data.sentiment;
  if (data.execution_enabled !== false || data.live_trading_authorized !== false || data.mode !== 'research_only' || !sentiment) return null;
  if (sentiment.status !== undefined && sentiment.status !== 'submitted_only') return null;
  if (sentiment.market_feed !== undefined && sentiment.market_feed !== false) return null;
  // Observed-at must be a real, fresh, timezone-stamped instant, not a
  // label: a future, stale or unparseable stamp cannot support a
  // current reading.
  const observed = observedAt(sentiment.timestamp);
  const now = Date.now();
  if (sentiment.source !== 'user_submitted_signals'
      || !Number.isFinite(observed) || observed > now + 5000
      || now - observed > MAX_SENTIMENT_AGE_MS) return null;
  if (sentiment.forecast_verified !== false) return null;
  if (!Number.isSafeInteger(sentiment.buffered_signals)
      || sentiment.buffered_signals < 1
      || sentiment.buffered_signals > MAX_BUFFERED_SIGNALS) return null;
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
      : !score ? <p role="status">Research sentiment unavailable. An empty buffer is not a sentiment reading, and this overview is not a forecast.</p>
      : <div>
        <p>Source: {data.sentiment.source} · Observed: <time dateTime={data.sentiment.timestamp}>{data.sentiment.timestamp}</time> · in-process submissions, not a market feed</p>
        <p>Submitted sentiment signals: {data.sentiment.buffered_signals}</p>
        <p>Weighted sentiment: {score}</p>
        <p>Forecast verified: no</p>
        <p>Satellite telemetry: {data.satellite?.telemetry_connected === true && data.satellite?.arbitrage_verified === false ? 'Connected' : 'Unavailable'}</p>
        <p>Latency arbitrage: Unavailable</p>
        <p>Trading execution: disabled</p>
      </div>}
  </section>;
}
