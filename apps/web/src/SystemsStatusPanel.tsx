import { useEffect, useState } from 'react';
import { authorizationHeader } from './dashboardData';
import { pollWhenVisible } from './visibility';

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
export function parseSystemsStatus(value: unknown): SystemsStatus | null {
  if (!value || typeof value !== 'object') return null;
  const data = value as Record<string, unknown>;
  if (data.live_trading_authorized !== false || data.execution_enabled !== false) return null;
  if (data.mode !== 'paper_only' || data.coverage_met !== true) return null;
  if (!Number.isSafeInteger(data.expected_systems) || (data.expected_systems as number) < 70) return null;
  if (!Number.isSafeInteger(data.total_systems)
    || (data.total_systems as number) < (data.expected_systems as number)) return null;
  if (typeof data.generated_at !== 'string' || !data.generated_at.trim()) return null;
  if (!Array.isArray(data.systems) || data.systems.length !== data.total_systems) return null;
  const systems: SystemStatusRow[] = [];
  for (const row of data.systems) {
    if (!row || typeof row !== 'object') return null;
    const item = row as Record<string, unknown>;
    if (typeof item.id !== 'string' || !item.id.trim()) return null;
    if (typeof item.name !== 'string' || !item.name.trim()) return null;
    if (typeof item.status !== 'string' || !item.status.trim()) return null;
    if (!['healthy', 'degraded', 'unavailable', 'unknown'].includes(item.health as string)) return null;
    if (item.last_run !== null && typeof item.last_run !== 'string') return null;
    systems.push({
      id: item.id, name: item.name, status: item.status,
      health: item.health as string, last_run: item.last_run as string | null,
    });
  }
  return {
    expected_systems: data.expected_systems as number,
    total_systems: data.total_systems as number,
    coverage_met: true,
    generated_at: data.generated_at,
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
    const controller = new AbortController();
    const load = async () => {
      try {
        const response = await fetch('/api/v1/intelligence/dashboard/systems-status', {
          signal: controller.signal, credentials: 'same-origin', cache: 'no-store',
          headers: { Authorization: authorizationHeader(authorization) },
        });
        if (response.status === 403) throw new Error('Access denied for this role.');
        if (!response.ok) throw new Error('Systems status unavailable');
        const parsed = parseSystemsStatus(await response.json());
        if (!parsed) throw new Error('Systems status unavailable');
        if (active) setState({ identity: authorization, data: parsed, error: null });
      } catch (err) {
        if (active && !controller.signal.aborted) {
          setState({
            identity: authorization, data: null,
            error: err instanceof Error ? err.message : 'Systems status unavailable',
          });
        }
      }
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
          <thead><tr><th>System</th><th>Status</th><th>Health</th><th>Last run</th></tr></thead>
          <tbody>{data.systems.map(system => <tr key={system.id}>
            <td>{system.name}</td><td>{system.status}</td><td>{system.health}</td>
            <td>{system.last_run ?? 'Unavailable'}</td>
          </tr>)}</tbody></table></div>
      </>}
  </section>;
}
