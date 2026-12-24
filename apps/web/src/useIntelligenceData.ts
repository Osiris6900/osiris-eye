import { useEffect, useState } from 'react';
import { authorizationHeader } from './dashboardData';
import { pollWhenVisible } from './visibility';
import { withRequestTimeout } from './requestTimeout';
import { readBoundedJson } from './boundedJson';

export interface IntelligenceOverview {
  mode: string;
  role?: string;
  execution_enabled: boolean;
  live_trading_authorized?: boolean;
  satellite: { telemetry_connected: boolean; arbitrage_verified: boolean };
  sentiment: {
    status?: string;
    source?: string;
    timestamp?: string;
    buffered_signals: number;
    weighted_sentiment: number | null;
    forecast_verified: boolean;
    market_feed?: boolean;
  };
}

/**
 * Sentiment is research data (#363): the overview requires the same
 * dashboard authorization as the control-plane snapshot, so this hook
 * never fetches without one and clears its state when the credential
 * changes or is disconnected.  A viewer credential is denied by the
 * backend (403); the panel is additionally only mounted for roles the
 * dashboard snapshot reports as research-allowed.
 */
export function useIntelligenceData(authorization: string) {
  const [state, setState] = useState<{
    identity: string; data: IntelligenceOverview | null; error: string | null;
  }>({ identity: '', data: null, error: null });
  useEffect(() => {
    if (!authorization.trim()) {
      setState({ identity: '', data: null, error: null });
      return;
    }
    let active = true;
    let inFlight = false;
    const controller = new AbortController();
    const load = async () => {
      // Never overlap polls: a slow response must not land after (and
      // overwrite) a newer one, and a hung one times out instead of
      // leaving the last sentiment reading on screen indefinitely.
      if (inFlight) return;
      inFlight = true;
      try {
        const result = await withRequestTimeout(async signal => {
          const response = await fetch('/api/v1/intelligence/dashboard/intelligence-overview', {
            signal, credentials: 'same-origin', cache: 'no-store',
            headers: { Authorization: authorizationHeader(authorization) },
          });
          if (response.status === 403) throw new Error('Access denied for this role.');
          if (!response.ok) throw new Error('Intelligence API unavailable');
          return await readBoundedJson(response) as IntelligenceOverview;
        }, 12_000, controller.signal);
        if (active) setState({ identity: authorization, data: result, error: null });
      } catch (err) {
        if (active && !controller.signal.aborted) {
          setState({
            identity: authorization, data: null,
            error: err instanceof Error ? err.message : 'Intelligence API unavailable',
          });
        }
      } finally { inFlight = false; }
    };
    void load();
    const stopPolling = pollWhenVisible(() => void load(), 15000);
    return () => { active = false; stopPolling(); controller.abort(); };
  }, [authorization]);
  const current = authorization.trim() && state.identity === authorization;
  return {
    data: current ? state.data : null,
    error: current ? state.error : null,
  };
}
