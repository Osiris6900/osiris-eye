import { useEffect, useState } from 'react';
import { count, object, readApi, rows, textValue, type Row } from './dashboardData';
import { pollWhenVisible } from './visibility';
import { withRequestTimeout } from './requestTimeout';

/**
 * Panels consuming previously unwired control-plane GET routes:
 * /status, /incidents/status, /jobs, /experiments and
 * /connections/keyless-freshness. Every route is auth-gated server-side
 * (research-read where noted); the panels additionally only mount for
 * an authorized dashboard session. A failed/invalid response renders
 * "unavailable" — never an empty list — while a valid empty array
 * renders an explicit "none recorded" state. Paper-only throughout:
 * any payload claiming live execution/trading is rejected whole.
 */

const ROLES = ['viewer', 'analyst', 'risk_officer', 'operator', 'security_admin'];
const label = (value: unknown): value is string =>
  typeof value === 'string' && value.trim().length > 0 && value.length <= 200;
const nonNegativeInt = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
// Timezone-stamped, bounded, not future: a timezone-less or future
// stamp is not point-in-time evidence for a recorded event.
const instant = (value: unknown): number =>
  typeof value === 'string' && value.length <= 64 &&
  /(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? Date.parse(value) : NaN;
const pastInstant = (value: unknown): boolean => {
  const stamp = instant(value);
  return Number.isFinite(stamp) && stamp <= Date.now() + 5000;
};
const unique = (values: unknown[]): boolean =>
  new Set(values).size === values.length;

export type ControlPlaneStatus = {
  role: string; storage: string; recent_job_count: number;
};
export function parseControlPlaneStatus(value: unknown): ControlPlaneStatus | null {
  const data = object(value);
  if (!data || data.configured !== true || data.live_execution !== false ||
      data.independent_host_acceptance !== false ||
      !ROLES.includes(String(data.role)) || !label(data.storage) ||
      !nonNegativeInt(data.recent_job_count)) return null;
  return { role: data.role as string, storage: data.storage, recent_job_count: data.recent_job_count };
}

export type IncidentStatus = {
  open_incidents: Row[]; kill_switch_latched: boolean;
  quarantined_peers: string[]; clock_decisions: Row[];
};
export function parseIncidentStatus(value: unknown): IncidentStatus | null {
  const data = object(value);
  if (!data || data.live_trading_authorized !== false ||
      data.paper_kill_switch_released !== false ||
      typeof data.kill_switch_latched !== 'boolean' ||
      !Array.isArray(data.open_incidents) || data.open_incidents.length > 1000 ||
      !Array.isArray(data.quarantined_peers) || data.quarantined_peers.length > 1000 ||
      !data.quarantined_peers.every(peer => label(peer)) ||
      !Array.isArray(data.clock_decisions) || data.clock_decisions.length > 1000) return null;
  const incidents = rows(data.open_incidents);
  if (incidents.length !== data.open_incidents.length ||
      !unique(incidents.map(row => row.incident_id)) ||
      !unique(data.quarantined_peers) ||
      !incidents.every(row => label(row.incident_id) && label(row.severity) &&
        label(row.source) && typeof row.summary === 'string' &&
        row.summary.length <= 1000 &&
        typeof row.kill_latched === 'boolean')) return null;
  const clocks = rows(data.clock_decisions);
  if (clocks.length !== data.clock_decisions.length ||
      !unique(clocks.map(row => row.peer_id)) ||
      !clocks.every(row => label(row.peer_id) && typeof row.admitted === 'boolean' &&
        row.time_source_authenticated === false && row.independent_host_verified === false)) return null;
  return {
    open_incidents: incidents, kill_switch_latched: data.kill_switch_latched,
    quarantined_peers: data.quarantined_peers as string[], clock_decisions: clocks,
  };
}

export function parseJobs(value: unknown): Row[] | null {
  const data = object(value);
  if (!data || !Array.isArray(data.jobs) || data.jobs.length > 100) return null;
  const jobs = rows(data.jobs);
  if (jobs.length !== data.jobs.length || !unique(jobs.map(job => job.id)) ||
      !jobs.every(job => label(job.id) && label(job.kind) && label(job.status) &&
        nonNegativeInt(job.attempts))) return null;
  return jobs;
}

export function parseExperiments(value: unknown): Row[] | null {
  const data = object(value);
  if (!data || !Array.isArray(data.experiments) || data.experiments.length > 100) return null;
  const experiments = rows(data.experiments);
  if (experiments.length !== data.experiments.length ||
      !unique(experiments.map(row => row.experiment_id)) ||
      !experiments.every(row => label(row.experiment_id) && label(row.status) &&
        pastInstant(row.created_at) && row.live_execution === false &&
        row.deployment_authorized === false)) return null;
  return experiments;
}

export type KeylessFreshness = {
  status: string; fresh: boolean; signals_allowed: boolean;
  records: number; stale_series: string[]; evaluated_at: string;
};
export function parseKeylessFreshness(value: unknown): KeylessFreshness | null {
  const data = object(value);
  if (!data || data.schema !== 'osiris.keyless-freshness.v1' ||
      data.licensed !== false || data.relay_to_peers_authorized !== false ||
      data.redistribution_authorized !== false ||
      data.live_trading_authorized !== false || data.live_execution !== false ||
      !['fresh', 'stale', 'unavailable'].includes(String(data.status)) ||
      typeof data.fresh !== 'boolean' || typeof data.signals_allowed !== 'boolean' ||
      data.fresh !== (data.status === 'fresh') || data.signals_allowed !== data.fresh ||
      !nonNegativeInt(data.records) ||
      (data.fresh && data.records === 0) ||
      !Array.isArray(data.stale_series) || data.stale_series.length > 64 ||
      !data.stale_series.every(series => label(series)) ||
      !unique(data.stale_series) ||
      (data.fresh && data.stale_series.length > 0) ||
      // Series rows back the fresh/stale claim: non-object rows or a
      // bogus evaluated_at cannot support it.
      !pastInstant(data.evaluated_at) ||
      // A fresh/signals-allowed claim is only as current as its
      // evaluation: the server stamps evaluated_at at request time,
      // so an old stamp replayed as "fresh" is stale evidence and
      // signals must be withheld (unavailable), not allowed.
      (data.fresh && Date.now() - instant(data.evaluated_at) > 5 * 60_000) ||
      !Array.isArray(data.series) || data.series.length > 64 ||
      // Fresh requires backing series rows, all fresh: an empty or
      // partly stale series list cannot support signals_allowed.
      (data.fresh && data.series.length === 0) ||
      !data.series.every(item => {
        const row = object(item);
        return !!row && label(row.provider) && label(row.symbol) &&
          typeof row.fresh === 'boolean' && row.stale === !row.fresh &&
          (!data.fresh || row.fresh);
      })) return null;
  return {
    status: data.status as string, fresh: data.fresh,
    signals_allowed: data.signals_allowed, records: data.records,
    stale_series: data.stale_series as string[],
    evaluated_at: data.evaluated_at as string,
  };
}

type PanelState<T> = { identity: string; data: T | null; error: string; received: number };

function useOpsPanel<T>(authorization: string, path: string, parse: (value: unknown) => T | null) {
  const [state, setState] = useState<PanelState<T>>(
    { identity: '', data: null, error: '', received: 0 });
  const [now, setNow] = useState(Date.now());
  const hasData = state.data !== null;
  useEffect(() => {
    if (!hasData) return;
    setNow(Date.now());
    return pollWhenVisible(() => setNow(Date.now()), 5000);
  }, [hasData]);
  useEffect(() => {
    if (!authorization.trim()) {
      setState({ identity: '', data: null, error: '', received: 0 }); return;
    }
    let active = true;
    let generation = 0;
    const parent = new AbortController();
    const load = async () => {
      // Each poll supersedes the previous one and carries its own
      // deadline: a hung response times out to "unavailable" instead
      // of accumulating overlapping polls, and a late older response
      // can never overwrite a newer snapshot.
      const current = ++generation;
      try {
        const parsed = parse(await withRequestTimeout(
          signal => readApi(path, authorization, signal), 12_000, parent.signal));
        if (!parsed) throw new Error('unavailable');
        if (active && current === generation) {
          setState({ identity: authorization, data: parsed, error: '', received: Date.now() });
        }
      } catch (error) {
        if (active && current === generation && !parent.signal.aborted) {
          setState({ identity: authorization, data: null, received: 0,
            error: error instanceof Error && error.message === 'Access denied for this role.'
              ? error.message : 'unavailable' });
        }
      }
    };
    void load();
    const stopPolling = pollWhenVisible(() => void load(), 30_000);
    return () => { active = false; generation += 1; stopPolling(); parent.abort(); };
    // parse is a module-level pure function per panel.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authorization, path]);
  const current = authorization.trim() !== '' && state.identity === authorization;
  // A snapshot older than three poll intervals (e.g. a long-hidden
  // tab) is expired evidence, not current state.
  const expired = current && state.data !== null && now - state.received > 90_000;
  return {
    data: current && !expired ? state.data : null,
    error: expired ? 'unavailable' : current ? state.error : '',
  };
}

function Shell({ title, error, unavailable, children }: {
  title: string; error: string; unavailable: string; children: React.ReactNode;
}) {
  return <section className="panel dashboard-panel" aria-label={title}>
    <div className="panel-head"><h2>{title}</h2><small>PAPER ONLY</small></div>
    {error === 'Access denied for this role.' ? <p>Access denied for this role.</p>
      : error ? <p role="status">{unavailable}</p>
      : children}
  </section>;
}
function Metrics({ values }: { values: [string, string][] }) {
  return <dl className="dashboard-metrics">{values.map(([name, value]) =>
    <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>;
}
const loading = (name: string) => <p role="status">Loading {name}…</p>;

export function ControlPlaneStatusPanel({ authorization }: { authorization: string }) {
  const { data, error } = useOpsPanel(authorization, '/status', parseControlPlaneStatus);
  return <Shell title="Control plane status" error={error}
    unavailable="Control plane status unavailable. No state is assumed.">
    {!data ? loading('control plane status') : <>
      <Metrics values={[
        ['Role', data.role], ['Storage', data.storage],
        ['Recent jobs', count(data.recent_job_count)],
        ['Live execution', 'Disabled (paper-only)'],
        ['Independent-host acceptance', 'Not verified'],
      ]}/>
      <p className="muted">Single-authority local control plane. This is not independent-host evidence.</p>
    </>}
  </Shell>;
}

export function IncidentsPanel({ authorization }: { authorization: string }) {
  const { data, error } = useOpsPanel(authorization, '/incidents/status', parseIncidentStatus);
  return <Shell title="Incidents & kill switch" error={error}
    unavailable="Incident status unavailable. An all-clear is not assumed.">
    {!data ? loading('incident status') : <>
      <Metrics values={[
        ['Open incidents', count(data.open_incidents.length)],
        ['Kill switch', data.kill_switch_latched ? 'Latched (paper execution halted)' : 'Not latched'],
        ['Quarantined peers', count(data.quarantined_peers.length)],
        ['Clock decisions', count(data.clock_decisions.length)],
      ]}/>
      {data.open_incidents.length === 0
        ? <p>No open incidents recorded.</p>
        : <>{data.open_incidents.slice(0, 20).map((row, i) => <p key={i}>
            <strong>{textValue(row.severity)}:</strong> {textValue(row.summary, 'Summary unavailable')}
            {' '}· source {textValue(row.source)}{row.kill_latched === true ? ' · kill latched' : ''}</p>)}
          {data.open_incidents.length > 20 &&
            <p className="muted">Showing first 20 of {count(data.open_incidents.length)} open incidents; {count(data.open_incidents.length - 20)} more not shown.</p>}</>}
      {/* Peer identities are not rendered: the count above is the
          operator signal, identities stay in the control plane. */}
      {data.quarantined_peers.length > 0 &&
        <p>Quarantined peers are counted above; peer identities are not shown.</p>}
      <p className="muted">Clock decisions use an unauthenticated time source; no independent host is verified.</p>
    </>}
  </Shell>;
}

export function JobsPanel({ authorization }: { authorization: string }) {
  const { data, error } = useOpsPanel(authorization, '/jobs', parseJobs);
  return <Shell title="Research jobs" error={error}
    unavailable="Research jobs unavailable. An empty queue is not assumed.">
    {!data ? loading('research jobs') : data.length === 0
      ? <p>No research jobs recorded.</p>
      : <div className="dashboard-table"><table><caption>Recent research jobs</caption>
          <thead><tr><th scope="col">Job</th><th scope="col">Kind</th><th scope="col">Status</th><th scope="col">Attempts</th></tr></thead>
          <tbody>{data.slice(0, 20).map(job => <tr key={String(job.id)}>
            <td>{textValue(job.id)}</td><td>{textValue(job.kind)}</td>
            <td>{textValue(job.status)}</td><td>{count(job.attempts)}</td></tr>)}</tbody>
        </table>
        {data.length > 20 && <p className="muted">Showing first 20 of {count(data.length)} jobs; {count(data.length - 20)} more not shown.</p>}
        </div>}
  </Shell>;
}

export function ExperimentsPanel({ authorization }: { authorization: string }) {
  const { data, error } = useOpsPanel(authorization, '/experiments?limit=20', parseExperiments);
  return <Shell title="Experiments" error={error}
    unavailable="Experiments unavailable. An empty registry is not assumed.">
    {!data ? loading('experiments') : data.length === 0
      ? <p>No experiments recorded.</p>
      : <><div className="dashboard-table"><table><caption>Recorded experiments</caption>
          <thead><tr><th scope="col">Experiment</th><th scope="col">Status</th><th scope="col">Created</th></tr></thead>
          <tbody>{data.slice(0, 20).map(row => <tr key={String(row.experiment_id)}>
            <td>{textValue(row.experiment_id)}</td><td>{textValue(row.status)}</td>
            <td>{textValue(row.created_at)}</td></tr>)}</tbody>
        </table></div>
        {data.length > 20 && <p className="muted">Showing first 20 of {count(data.length)} experiments; {count(data.length - 20)} more not shown.</p>}
        <p className="muted">Research records only. Deployment is not authorized by an experiment.</p></>}
  </Shell>;
}

export function KeylessFreshnessPanel({ authorization }: { authorization: string }) {
  const { data, error } = useOpsPanel(
    authorization, '/connections/keyless-freshness', parseKeylessFreshness);
  return <Shell title="Keyless data freshness" error={error}
    unavailable="Keyless freshness unavailable. Signals are withheld, not assumed fresh.">
    {!data ? loading('keyless freshness') : <>
      <Metrics values={[
        ['Freshness', data.status], ['Archive records', count(data.records)],
        ['Signals', data.signals_allowed ? 'Allowed (fresh keyless data)' : 'Withheld'],
        ['Licensed', 'No (licensed=false)'], ['Peer relay', 'Not authorized'],
        ['Evaluated at', data.evaluated_at],
      ]}/>
      {data.stale_series.length > 0
        ? <p>Stale or missing series: {data.stale_series.slice(0, 20).join(', ')}
            {data.stale_series.length > 20 &&
              <> · {count(data.stale_series.length - 20)} more not shown</>}</p>
        : data.fresh ? <p>All expected keyless series are fresh.</p>
        : <p>No keyless series are fresh yet.</p>}
      <p className="muted">Keyless public data only — unlicensed, never relayed to peers, never a live-trading authorization.</p>
    </>}
  </Shell>;
}
