import { useEffect, useState } from 'react';
import { authorizationHeader } from './dashboardData';
import { pollWhenVisible } from './visibility';
import { withRequestTimeout } from './requestTimeout';
import { readBoundedJson } from './boundedJson';

export interface SystemStatusRow {
  id: string;
  name: string;
  status: string;
  health: string;
  last_run: string | null;
}

export interface SystemsStatus {
  expected_systems: number;
  total_systems: number;
  coverage_met: boolean;
  generated_at: string;
  systems: SystemStatusRow[];
}

/**
 * Strict shape check: the panel only renders a snapshot that is
 * paper-only, covers the expected 70 systems, and whose rows match
 * the reported total. Anything else is "unavailable", never a
 * fabricated all-healthy board.
 */
function instant(value: unknown): number {
  return typeof value === 'string' && /(?:Z|[+-]\d{2}:\d{2})$/.test(value)
    ? Date.parse(value) : NaN;
}

export function parseSystemsStatus(value: unknown): SystemsStatus | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const data = value as Record<string, unknown>;
  if (data.schema !== 'osiris.systems_status.v1') return null;
  if (data.live_trading_authorized !== false || data.execution_enabled !== false) return null;
  if (data.mode !== 'paper_only' || data.coverage_met !== true) return null;
  if (!Number.isSafeInteger(data.expected_systems) || (data.expected_systems as number) < 70
    || (data.expected_systems as number) > 1000) return null;
  if (!Number.isSafeInteger(data.total_systems)
    || (data.total_systems as number) < (data.expected_systems as number)
    || (data.total_systems as number) > 1000) return null;
  // The backend stamps generated_at at response time and the panel
  // polls every 30s: a stale or future board is not current health.
  const generated = instant(data.generated_at);
  if (!Number.isFinite(generated) || generated > Date.now() + 5000
    || Date.now() - generated > 300_000) return null;
  if (!Array.isArray(data.systems) || data.systems.length !== data.total_systems) return null;
  const systems: SystemStatusRow[] = [];
  const seen = new Set<string>();
  for (const row of data.systems) {
    if (!row || typeof row !== 'object' || Array.isArray(row)) return null;
    const item = row as Record<string, unknown>;
    if (typeof item.id !== 'string' || !item.id.trim() || item.id.length > 128
      || seen.has(item.id)) return null;
    seen.add(item.id);
    if (typeof item.name !== 'string' || !item.name.trim() || item.name.length > 200) return null;
    if (typeof item.status !== 'string' || !item.status.trim() || item.status.length > 64) return null;
    if (!['healthy', 'degraded', 'unavailable', 'unknown'].includes(item.health as string)) return null;
    // Health is earned by a recorded run: "healthy" with no run, or
    // "unknown" carrying one, is a fabricated/inconsistent board.
    if ((item.health === 'unknown') !== (item.last_run === null)) return null;
    if (item.last_run !== null
      && (!Number.isFinite(instant(item.last_run)) || instant(item.last_run) > generated + 5000)) return null;
    // Health decays: a run from long ago does not prove the system
    // is healthy now, so stale "healthy" is shown as stale, never
    // as current health.
    const staleHealthy = item.health === 'healthy' && item.last_run !== null &&
      generated - instant(item.last_run) > 24 * 3_600_000;
    systems.push({
      id: item.id, name: item.name, status: item.status,
      health: staleHealthy ? 'stale' : item.health as string,
      last_run: item.last_run as string | null,
    });
  }
  return {
    expected_systems: data.expected_systems as number,
    total_systems: data.total_systems as number,
    coverage_met: true,
    generated_at: data.generated_at as string,
    systems,
  };
}

export function SystemsStatusPanel({ authorization }: { authorization: string }) {
  const [state, setState] = useState<{
    identity: string; data: SystemsStatus | null; error: string | null;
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
      if (inFlight) return;
      inFlight = true;
      try {
        const parsed = await withRequestTimeout(async signal => {
          const response = await fetch('/api/v1/intelligence/dashboard/systems-status', {
            signal, credentials: 'same-origin', cache: 'no-store',
            headers: { Authorization: authorizationHeader(authorization) },
          });
          if (response.status === 403) throw new Error('Access denied for this role.');
          if (!response.ok) throw new Error('Systems status unavailable');
          const value = parseSystemsStatus(await readBoundedJson(response));
          if (!value) throw new Error('Systems status unavailable');
          return value;
        }, 12_000, controller.signal);
        if (active) setState({ identity: authorization, data: parsed, error: null });
      } catch (err) {
        if (active && !controller.signal.aborted) {
          setState({
            identity: authorization, data: null,
            error: err instanceof Error ? err.message : 'Systems status unavailable',
          });
        }
      } finally { inFlight = false; }
    };
    void load();
    const stopPolling = pollWhenVisible(() => void load(), 30000);
    return () => { active = false; stopPolling(); controller.abort(); };
  }, [authorization]);

  const current = authorization.trim() && state.identity === authorization;
  const data = current ? state.data : null;
  const error = current ? state.error : null;
  const unknown = data?.systems.filter(system => system.health === 'unknown').length;

  return <section className="panel dashboard-panel" aria-label="Systems status">
    <div className="panel-head"><h2>Systems status</h2><small>PAPER ONLY · NO EXECUTION</small></div>
    {error === 'Access denied for this role.' ? <p>Access denied for this role.</p>
      : error ? <p role="status">Systems status unavailable — API connection required.</p>
      : !data ? <p role="status">Loading systems status…</p>
      : <>
        <p>{data.total_systems} systems registered (expected {data.expected_systems}) · as of {data.generated_at}</p>
        <p>{unknown} systems have no run recorded in this process; their health is unknown, not assumed healthy.</p>
        <div className="dashboard-table"><table><caption>Per-system status, health and last run</caption>
          <thead><tr><th scope="col">System</th><th scope="col">Status</th><th scope="col">Health</th><th scope="col">Last run</th></tr></thead>
          <tbody>{data.systems.map(system => <tr key={system.id}>
            <td>{system.name}</td><td>{system.status}</td><td>{system.health}</td>
            <td>{system.last_run ?? 'Unavailable'}</td>
          </tr>)}</tbody></table></div>
      </>}
  </section>;
}
