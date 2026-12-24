import { useEffect, useRef, useState } from 'react';
import {
  amount, authorizationHeader, count, object, rows, textValue, type Row,
} from './dashboardData';
import { pollWhenVisible } from './visibility';
import { withRequestTimeout } from './requestTimeout';
import { readBoundedJson, readBoundedText } from './boundedJson';

/**
 * Panels for the remaining role-token-compatible GET routes.
 *
 * Wired here (all auth-gated server-side by role/Session RBAC, and only
 * mounted inside an authorized dashboard session):
 *   GET /health (public route; no credential is sent to it)
 *   GET /api/v1/intelligence/dashboard/dedicated/status (research-read)
 *   GET /research-lab/gated/durable-storage/status (read_research)
 *   GET /control-plane/attribution (research-read)
 *   GET /control-plane/execution/tca (research-read)
 *   GET /control-plane/command-centre (operations, MFA session)
 *   GET /control-plane/metrics (read)
 *   GET /control-plane/{experiments,features/snapshots,
 *       model-drift/reports,model-drift/quarantines,shadow/runs,
 *       shadow/comparisons,signals,signals/{id}/audit} lookups
 *       (research-read, fetched only on explicit submit)
 * The regime out-of-sample route is wired in DashboardWorkspace's
 * market diagnostic. Every other unwired GET route is dispositioned
 * in docs/DASHBOARD_ROUTE_WIRING.md (projected already, internal
 * replication export, or shared-token-only routes that must not be
 * fed a role token).
 *
 * A failed/invalid response renders "unavailable" — never an empty
 * state — while a valid empty/not-recorded answer renders an explicit
 * "none recorded" state. Paper-only throughout: any payload claiming
 * live execution/trading, deployment, or independent approval is
 * rejected whole. Only allowlisted summary fields are rendered;
 * stored request/inputs/result bodies are never copied through.
 */

const label = (value: unknown): value is string =>
  typeof value === 'string' && value.trim().length > 0 && value.length <= 200;
const nonNegativeInt = (value: unknown): value is number =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
const decimal = (value: unknown): value is string => amount(value) !== 'Unavailable';
const shortHash = (value: unknown): string =>
  typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)
    ? `${value.slice(0, 12)}…` : 'Unavailable';

// --- parsers ---------------------------------------------------------------

export type ApiHealth = {
  status: string; data_store: string; module_count: number; clock_status: string;
};
export function parseApiHealth(value: unknown): ApiHealth | null {
  const data = object(value);
  const clock = object(data?.clock_health);
  if (!data || !['ok', 'degraded'].includes(String(data.status)) ||
      data.mode !== 'research_only' || data.live_execution !== false ||
      !['sqlite', 'unavailable'].includes(String(data.data_store)) ||
      !nonNegativeInt(data.module_count) || !clock ||
      !['healthy', 'degraded'].includes(String(clock.status)) ||
      clock.live_trading_authorized === true ||
      // "ok" is earned server-side; a payload claiming ok with a dead
      // store or degraded clock is inconsistent and rejected whole.
      (data.status === 'ok' &&
        (data.data_store !== 'sqlite' || clock.status !== 'healthy'))) return null;
  return {
    status: data.status as string, data_store: data.data_store as string,
    module_count: data.module_count, clock_status: clock.status as string,
  };
}

export type DedicatedStatus = {
  ran: boolean; gate_passed: boolean | null; status: string; ran_at: string;
  systems: [string, string][]; gate_reasons: string[];
};
export function parseDedicatedStatus(value: unknown): DedicatedStatus | null {
  const data = object(value);
  if (!data || data.live_trading_authorized !== false ||
      typeof data.ran !== 'boolean' || !object(data.systems)) return null;
  const systems = Object.entries(data.systems as Row);
  if (systems.length > 32 ||
      !systems.every(([id, row]) => /^\d{1,3}$/.test(id) && label(object(row)?.status))) {
    return null;
  }
  if (!data.ran) {
    // Not run in this process: health is unknown, never fabricated.
    if (data.gate_passed !== null || systems.length !== 0) return null;
    return { ran: false, gate_passed: null, status: 'not recorded', ran_at: '',
      systems: [], gate_reasons: [] };
  }
  if (typeof data.gate_passed !== 'boolean' || data.paper_only !== true ||
      !label(data.status) || !label(data.ran_at) ||
      !Array.isArray(data.gate_reasons) || data.gate_reasons.length > 32 ||
      !data.gate_reasons.every(reason => label(reason)) ||
      data.gate_passed !== (data.gate_reasons.length === 0) ||
      systems.length === 0) return null;
  return {
    ran: true, gate_passed: data.gate_passed, status: data.status,
    ran_at: data.ran_at,
    systems: systems.map(([id, row]) => [id, String(object(row)?.status)]),
    gate_reasons: data.gate_reasons as string[],
  };
}

export type DurableStorage = {
  configured: boolean; durable: boolean; entries: number | null;
  namespaces: [string, number][]; storage: string; fail_closed: boolean;
};
export function parseDurableStorage(value: unknown): DurableStorage | null {
  const data = object(value);
  if (!data || data.live_trading_authorized !== false ||
      data.live_execution !== false || typeof data.configured !== 'boolean' ||
      typeof data.durable !== 'boolean') return null;
  if (!data.configured) {
    if (data.durable !== false ||
        typeof data.stateful_routes_fail_closed !== 'boolean') return null;
    return { configured: false, durable: false, entries: null, namespaces: [],
      storage: 'not configured', fail_closed: data.stateful_routes_fail_closed };
  }
  const namespaces = object(data.namespaces);
  if (data.valid !== true || data.durable !== true ||
      !nonNegativeInt(data.entries) || !label(data.storage) || !namespaces) return null;
  const entries = Object.entries(namespaces);
  if (entries.length > 64 ||
      !entries.every(([name, n]) => label(name) && nonNegativeInt(n)) ||
      entries.reduce((sum, [, n]) => sum + (n as number), 0) !== data.entries) return null;
  return {
    configured: true, durable: true, entries: data.entries,
    namespaces: entries.map(([name, n]) => [name, n as number]),
    storage: data.storage, fail_closed: false,
  };
}

export type Attribution = {
  fill_count: number; realized_pnl: string; tagged: number; unattributed: number;
  missing_reference: number; coverage_complete: boolean;
  strategies: { name: string; realized_pnl: string; fees: string;
    slippage: string; fills: number }[];
};
export function parseAttribution(value: unknown): Attribution | null {
  const data = object(value);
  const strategies = object(data?.strategies);
  if (!data || data.source !== 'canonical-paper-execution-ledger' ||
      data.live_execution !== false || data.live_trading_authorized !== false ||
      data.unrealized_pnl_attributed !== false ||
      !nonNegativeInt(data.fill_count) || !decimal(data.realized_pnl) ||
      !nonNegativeInt(data.strategy_tagged_fill_count) ||
      !nonNegativeInt(data.unattributed_fill_count) ||
      !nonNegativeInt(data.missing_reference_fill_count) ||
      typeof data.slippage_coverage_complete !== 'boolean' ||
      data.strategy_tagged_fill_count + data.unattributed_fill_count !== data.fill_count ||
      data.slippage_coverage_complete !==
        (data.strategy_tagged_fill_count === data.fill_count) ||
      !strategies) return null;
  const entries = Object.entries(strategies);
  if (entries.length > 128) return null;
  const parsed: Attribution['strategies'] = [];
  for (const [name, raw] of entries) {
    const row = object(raw);
    if (!label(name) || !row || !decimal(row.realized_pnl) || !decimal(row.fees) ||
        !decimal(row.slippage) || !nonNegativeInt(row.fills)) return null;
    parsed.push({ name, realized_pnl: row.realized_pnl, fees: row.fees,
      slippage: row.slippage, fills: row.fills });
  }
  if (parsed.reduce((sum, row) => sum + row.fills, 0) !== data.fill_count) return null;
  return {
    fill_count: data.fill_count, realized_pnl: data.realized_pnl,
    tagged: data.strategy_tagged_fill_count,
    unattributed: data.unattributed_fill_count,
    missing_reference: data.missing_reference_fill_count,
    coverage_complete: data.slippage_coverage_complete, strategies: parsed,
  };
}

export type ExecutionTca = {
  fill_count: number; analyzed: number; missing_reference: number;
  coverage_complete: boolean; totals: Row | null; orders: Row[];
};
export function parseExecutionTca(value: unknown): ExecutionTca | null {
  const data = object(value);
  if (!data || data.source !== 'canonical-paper-execution-ledger' ||
      data.live_execution !== false || data.executed_quantity_only !== true ||
      data.unfilled_opportunity_cost_included !== false ||
      data.production_calibrated !== false ||
      data.benchmark_market_data_independently_verified !== false ||
      !nonNegativeInt(data.fill_count) ||
      !nonNegativeInt(data.analyzed_fill_count) ||
      !nonNegativeInt(data.missing_reference_fill_count) ||
      data.analyzed_fill_count + data.missing_reference_fill_count !== data.fill_count ||
      data.reference_coverage_complete !== (data.missing_reference_fill_count === 0) ||
      !Array.isArray(data.orders) || data.orders.length > 1000) return null;
  const orders = rows(data.orders);
  if (orders.length !== data.orders.length ||
      new Set(orders.map(order => order.client_order_id)).size !== orders.length ||
      !orders.every(order => label(order.client_order_id) && label(order.symbol) &&
        label(order.side) && label(order.strategy) && label(order.status) &&
        decimal(order.executed_shortfall) &&
        decimal(order.executed_shortfall_bps) &&
        nonNegativeInt(order.fill_count))) return null;
  const totals = data.totals === null ? null : object(data.totals);
  if ((data.analyzed_fill_count === 0) !== (totals === null)) return null;
  if (totals && (!decimal(totals.executed_shortfall) ||
      !decimal(totals.executed_shortfall_bps) || !decimal(totals.fees) ||
      !nonNegativeInt(totals.order_count) ||
      !nonNegativeInt(totals.fill_count) ||
      // Totals must reconcile with the order rows they summarise; a
      // mismatch is a partial/mixed payload, not a cost board.
      totals.order_count !== orders.length ||
      totals.fill_count !== data.analyzed_fill_count ||
      orders.reduce((sum, order) => sum + (order.fill_count as number), 0)
        !== data.analyzed_fill_count)) return null;
  return {
    fill_count: data.fill_count, analyzed: data.analyzed_fill_count,
    missing_reference: data.missing_reference_fill_count,
    coverage_complete: data.reference_coverage_complete === true,
    totals, orders,
  };
}

export type CommandCentre = {
  overall_status: string; open_incidents: number; kill_switch_latched: boolean;
  pending_alerts: number; delivered_alerts: number; recovery_state: string;
  quarantined_peers: number | null; peer_telemetry_state: string;
};
export function parseCommandCentre(value: unknown): CommandCentre | null {
  const data = object(value);
  const incidents = object(data?.incidents);
  const alerts = object(data?.alerts);
  const recovery = object(data?.recovery);
  const node = object(data?.node_health);
  if (!data || data.schema !== 'osiris.command_centre.v1' ||
      data.live_trading_authorized !== false ||
      data.independent_host_verified !== false ||
      !['critical', 'degraded', 'no_known_incidents'].includes(String(data.overall_status)) ||
      !incidents || !nonNegativeInt(incidents.open_count) ||
      !Array.isArray(incidents.open) || incidents.open.length > 10_000 ||
      incidents.open.length !== incidents.open_count ||
      typeof incidents.kill_switch_latched !== 'boolean' ||
      !alerts || !nonNegativeInt(alerts.pending_count) ||
      !nonNegativeInt(alerts.delivered_count) ||
      !recovery || !label(recovery.state) ||
      recovery.paper_kill_switch_released !== false ||
      recovery.independent_host_verified !== false ||
      recovery.independent_operator_accepted !== false ||
      // A latched kill switch can never read as "no known incidents".
      (incidents.kill_switch_latched && data.overall_status !== 'critical') ||
      (data.overall_status === 'no_known_incidents' &&
        (incidents.open_count > 0 || alerts.pending_count > 0))) return null;
  const quarantined = node && Array.isArray(node.quarantined_peers)
    ? node.quarantined_peers.length : null;
  const peerState = object(node?.peer_telemetry)?.state;
  return {
    overall_status: data.overall_status as string,
    open_incidents: incidents.open_count,
    kill_switch_latched: incidents.kill_switch_latched,
    pending_alerts: alerts.pending_count,
    delivered_alerts: alerts.delivered_count,
    recovery_state: recovery.state,
    quarantined_peers: quarantined,
    peer_telemetry_state: label(peerState) ? peerState : 'unavailable',
  };
}

export type Metrics = {
  requests: { component: string; status_class: string; total: string }[];
  peer_gauges: [string, string][];
};
const PEER_GAUGES = [
  'osiris_p2p_peer_count', 'osiris_p2p_connections', 'osiris_p2p_disconnects',
  'osiris_p2p_published_messages', 'osiris_p2p_verified_receipts',
  'osiris_p2p_unconfirmed_timeouts',
];
export function parseMetrics(text: unknown): Metrics | null {
  if (typeof text !== 'string' || text.length > 65_536) return null;
  const requests: Metrics['requests'] = [];
  const peer_gauges: Metrics['peer_gauges'] = [];
  // A Prometheus scrape has one series per label set: a duplicate
  // series/gauge is a mixed or replayed scrape, and rendering both
  // rows double-counts traffic/peers (and collides as React keys).
  const seenSeries = new Set<string>();
  for (const line of text.split('\n')) {
    if (!line || line.startsWith('#')) continue;
    const request = line.match(
      /^osiris_requests_total\{component="([a-z_]{1,64})",status_class="([1-5]xx)"\} (\d{1,20}(?:\.\d{1,6})?)$/);
    if (request) {
      const key = `requests:${request[1]}:${request[2]}`;
      if (seenSeries.has(key)) return null;
      seenSeries.add(key);
      requests.push({ component: request[1], status_class: request[2], total: request[3] });
      continue;
    }
    const duration = line.match(
      /^osiris_request_duration_ms_sum\{component="([a-z_]{1,64})",status_class="([1-5]xx)"\} \d{1,20}(?:\.\d{1,6})?$/);
    if (duration) {
      const key = `duration:${duration[1]}:${duration[2]}`;
      if (seenSeries.has(key)) return null;
      seenSeries.add(key);
      continue;
    }
    const gauge = line.match(/^(osiris_p2p_[a-z_]+) (\d{1,20}(?:\.\d{1,6})?)$/);
    if (gauge && PEER_GAUGES.includes(gauge[1])) {
      if (seenSeries.has(gauge[1])) return null;
      seenSeries.add(gauge[1]);
      peer_gauges.push([gauge[1].replace('osiris_p2p_', '').replaceAll('_', ' '), gauge[2]]);
      continue;
    }
    // Any unrecognized series rejects the whole scrape rather than
    // rendering a partial, possibly mislabelled, metrics board.
    return null;
  }
  if (requests.length > 64 || peer_gauges.length > PEER_GAUGES.length) return null;
  return { requests, peer_gauges };
}

// --- fetching --------------------------------------------------------------

type PanelError = '' | 'denied' | 'unavailable';

function useRoutePanel<T>(
  authorization: string, url: string,
  parse: (value: unknown) => T | null,
  options: { sendAuth?: boolean; degradedBody?: boolean; text?: boolean } = {},
) {
  const [state, setState] = useState<{ identity: string; data: T | null; error: PanelError }>(
    { identity: '', data: null, error: '' });
  const { sendAuth = true, degradedBody = false, text = false } = options;
  useEffect(() => {
    if (!authorization.trim()) { setState({ identity: '', data: null, error: '' }); return; }
    let active = true;
    let inFlight = false;
    const controller = new AbortController();
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const parsed = await withRequestTimeout(async signal => {
          const response = await fetch(url, {
            signal, cache: 'no-store',
            headers: sendAuth ? { Authorization: authorizationHeader(authorization) } : {},
          });
          if (response.status === 403) throw new Error('denied');
          // /health answers 503 with an honest degraded body when the
          // store is down; that body is data, not an empty state.
          if (!response.ok && !(degradedBody && response.status === 503)) {
            throw new Error('unavailable');
          }
          const value = parse(text ? await readBoundedText(response) : await readBoundedJson(response));
          if (!value) throw new Error('unavailable');
          return value;
        }, 12_000, controller.signal);
        if (active) setState({ identity: authorization, data: parsed, error: '' });
      } catch (error) {
        if (active && !controller.signal.aborted) {
          setState({ identity: authorization, data: null,
            error: error instanceof Error && error.message === 'denied'
              ? 'denied' : 'unavailable' });
        }
      } finally { inFlight = false; }
    };
    void load();
    const stopPolling = pollWhenVisible(() => void load(), 30_000);
    return () => { active = false; stopPolling(); controller.abort(); };
    // parse is a module-level pure function per panel.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authorization, url, sendAuth, degradedBody, text]);
  const current = authorization.trim() !== '' && state.identity === authorization;
  return { data: current ? state.data : null, error: current ? state.error : '' as PanelError };
}

function Shell({ title, error, unavailable, denied, children }: {
  title: string; error: PanelError; unavailable: string; denied?: string;
  children: React.ReactNode;
}) {
  return <section className="panel dashboard-panel" aria-label={title}>
    <div className="panel-head"><h2>{title}</h2><small>PAPER ONLY</small></div>
    {error === 'denied' ? <p>{denied ?? 'Access denied for this role.'}</p>
      : error ? <p role="status">{unavailable}</p>
      : children}
  </section>;
}
function MetricsList({ values }: { values: [string, string][] }) {
  return <dl className="dashboard-metrics">{values.map(([name, value]) =>
    <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>;
}
const loading = (name: string) => <p role="status">Loading {name}…</p>;

// --- panels ----------------------------------------------------------------

export function ApiHealthPanel({ authorization }: { authorization: string }) {
  const { data, error } = useRoutePanel(authorization, '/api/health', parseApiHealth,
    { sendAuth: false, degradedBody: true });
  return <Shell title="API health" error={error}
    unavailable="API health unavailable. A healthy backend is not assumed.">
    {!data ? loading('API health') : <>
      <MetricsList values={[
        ['Status', data.status], ['Data store', data.data_store],
        ['Host clock', data.clock_status],
        ['Registered modules', count(data.module_count)],
        ['Mode', 'Research only · live execution disabled'],
      ]}/>
      {data.status !== 'ok' &&
        <p role="alert">Backend is degraded. Paper results may be withheld until the store and clock recover.</p>}
      <p className="muted">Local process health only; this is not independent-host evidence.</p>
    </>}
  </Shell>;
}

export function DedicatedSystemsPanel({ authorization }: { authorization: string }) {
  const { data, error } = useRoutePanel(authorization,
    '/api/v1/intelligence/dashboard/dedicated/status', parseDedicatedStatus);
  return <Shell title="Dedicated systems gate" error={error}
    unavailable="Dedicated systems status unavailable. A passed gate is not assumed.">
    {!data ? loading('dedicated systems status') : !data.ran
      ? <p>No dedicated-systems gate run recorded in this process. System health is unknown, not assumed healthy.</p>
      : <>
        <MetricsList values={[
          ['Gate', data.gate_passed ? 'Passed (paper only)' : 'Rejected (paper orders withheld)'],
          ['Status', data.status], ['Last run', data.ran_at],
        ]}/>
        <div className="dashboard-table"><table><caption>Dedicated system states</caption>
          <thead><tr><th scope="col">System</th><th scope="col">State</th></tr></thead>
          <tbody>{data.systems.map(([id, status]) =>
            <tr key={id}><td>{id}</td><td>{status}</td></tr>)}</tbody>
        </table></div>
        {data.gate_reasons.length > 0 &&
          <p>Gate reasons: {data.gate_reasons.join(', ')}</p>}
        <p className="muted">Last run in this process only. Advisory systems never authorize routing or live trading.</p>
      </>}
  </Shell>;
}

export function DurableStoragePanel({ authorization }: { authorization: string }) {
  const { data, error } = useRoutePanel(authorization,
    '/api/research-lab/gated/durable-storage/status', parseDurableStorage);
  return <Shell title="Research-lab durable storage" error={error}
    unavailable="Durable storage status unavailable. Durable research records are not assumed.">
    {!data ? loading('durable storage status') : !data.configured ? <>
      <p>Durable storage is not configured. Research-lab records are not durable.</p>
      <MetricsList values={[
        ['Configured', 'No'], ['Durable', 'No'],
        ['Stateful routes', data.fail_closed
          ? 'Fail closed (production-like environment)' : 'Ephemeral (development)'],
      ]}/>
    </> : <>
      <MetricsList values={[
        ['Configured', 'Yes'], ['Hash chain', 'Verified'],
        ['Entries', count(data.entries ?? undefined)], ['Storage', data.storage],
      ]}/>
      {data.namespaces.length === 0
        ? <p>No durable research entries recorded yet.</p>
        : <div className="dashboard-table"><table><caption>Durable entries by namespace</caption>
            <thead><tr><th scope="col">Namespace</th><th scope="col">Entries</th></tr></thead>
            <tbody>{data.namespaces.map(([name, n]) =>
              <tr key={name}><td>{name}</td><td>{count(n)}</td></tr>)}</tbody>
          </table></div>}
      <p className="muted">Append-only local hash chain. This is not a backup or independent-host evidence.</p>
    </>}
  </Shell>;
}

export function AttributionPanel({ authorization }: { authorization: string }) {
  const { data, error } = useRoutePanel(authorization,
    '/api/control-plane/attribution', parseAttribution);
  return <Shell title="Paper strategy attribution" error={error}
    unavailable="Strategy attribution unavailable. No zero P&L is substituted.">
    {!data ? loading('strategy attribution') : <>
      <MetricsList values={[
        ['Paper fills', count(data.fill_count)],
        ['Realized P&L (paper)', data.realized_pnl],
        ['Strategy-tagged fills', count(data.tagged)],
        ['Unattributed fills', count(data.unattributed)],
        ['Missing reference price', count(data.missing_reference)],
        ['Slippage coverage', data.coverage_complete ? 'Complete' : 'Partial — untagged fills excluded'],
      ]}/>
      {data.fill_count === 0
        ? <p>No paper fills recorded on the canonical ledger yet.</p>
        : <div className="dashboard-table"><table><caption>Attribution by strategy</caption>
            <thead><tr><th scope="col">Strategy</th><th scope="col">Fills</th><th scope="col">Realized P&L</th><th scope="col">Fees</th><th scope="col">Slippage</th></tr></thead>
            <tbody>{data.strategies.map(row => <tr key={row.name}>
              <td>{row.name}</td><td>{count(row.fills)}</td><td>{row.realized_pnl}</td>
              <td>{row.fees}</td><td>{row.slippage}</td></tr>)}</tbody>
          </table></div>}
      <p className="muted">Canonical paper ledger only. Unrealized P&L is not attributed; slippage is diagnostic, not additional P&L.</p>
    </>}
  </Shell>;
}

export function ExecutionTcaPanel({ authorization }: { authorization: string }) {
  const { data, error } = useRoutePanel(authorization,
    '/api/control-plane/execution/tca', parseExecutionTca);
  return <Shell title="Paper execution costs (TCA)" error={error}
    unavailable="Execution cost analysis unavailable. Zero costs are not assumed.">
    {!data ? loading('execution cost analysis') : <>
      <MetricsList values={[
        ['Paper fills', count(data.fill_count)],
        ['Analyzed fills', count(data.analyzed)],
        ['Missing reference price', count(data.missing_reference)],
        ['Reference coverage', data.coverage_complete ? 'Complete' : 'Partial — missing fills excluded, never zero-filled'],
        ...(data.totals ? [
          ['Executed shortfall', textValue(data.totals.executed_shortfall)] as [string, string],
          ['Shortfall (bps)', textValue(data.totals.executed_shortfall_bps)] as [string, string],
          ['Fees', textValue(data.totals.fees)] as [string, string],
        ] : []),
      ]}/>
      {data.analyzed === 0
        ? <p>No strategy-tagged paper fills analyzed yet. Costs are unknown, not zero.</p>
        : <div className="dashboard-table"><table><caption>Per-order execution costs</caption>
            <thead><tr><th scope="col">Order</th><th scope="col">Symbol</th><th scope="col">Side</th><th scope="col">Strategy</th><th scope="col">Status</th><th scope="col">Shortfall (bps)</th></tr></thead>
            <tbody>{data.orders.slice(0, 20).map(order =>
              <tr key={String(order.client_order_id)}>
                <td>{textValue(order.client_order_id)}</td><td>{textValue(order.symbol)}</td>
                <td>{textValue(order.side)}</td><td>{textValue(order.strategy)}</td>
                <td>{textValue(order.status)}</td>
                <td>{textValue(order.executed_shortfall_bps)}</td></tr>)}</tbody>
          </table></div>}
      <p className="muted">Executed paper quantity only; unfilled opportunity cost is excluded and benchmarks are not independently verified.</p>
    </>}
  </Shell>;
}

export function CommandCentrePanel({ authorization }: { authorization: string }) {
  const { data, error } = useRoutePanel(authorization,
    '/api/control-plane/command-centre', parseCommandCentre);
  return <Shell title="Command centre" error={error}
    denied="Access denied for this role. Command centre requires an operator MFA session."
    unavailable="Command centre unavailable. An all-clear is not assumed.">
    {!data ? loading('command centre') : <>
      <MetricsList values={[
        ['Overall', data.overall_status.replaceAll('_', ' ')],
        ['Open incidents', count(data.open_incidents)],
        ['Kill switch', data.kill_switch_latched ? 'Latched (paper execution halted)' : 'Not latched'],
        ['Pending alerts', count(data.pending_alerts)],
        ['Delivered alerts', count(data.delivered_alerts)],
        ['Recovery state', data.recovery_state.replaceAll('_', ' ')],
        ['Quarantined peers', data.quarantined_peers === null
          ? 'Unavailable' : count(data.quarantined_peers)],
        ['Peer telemetry', data.peer_telemetry_state],
        ['Independent host', 'Not verified'],
      ]}/>
      {data.overall_status === 'no_known_incidents' &&
        <p>No open incidents or pending alerts recorded. This is not independent-host acceptance.</p>}
      <p className="muted">Operator view of local records only. Recovery time and independent-operator acceptance are not established.</p>
    </>}
  </Shell>;
}

export function MetricsPanel({ authorization }: { authorization: string }) {
  const { data, error } = useRoutePanel(authorization,
    '/api/control-plane/metrics', parseMetrics, { text: true });
  return <Shell title="Request metrics" error={error}
    unavailable="Request metrics unavailable. Zero traffic is not assumed.">
    {!data ? loading('request metrics') : <>
      {data.requests.length === 0
        ? <p>No request metrics recorded yet.</p>
        : <div className="dashboard-table"><table><caption>Recorded API requests</caption>
            <thead><tr><th scope="col">Component</th><th scope="col">Status class</th><th scope="col">Requests</th></tr></thead>
            <tbody>{data.requests.map(row =>
              <tr key={`${row.component}-${row.status_class}`}>
                <td>{row.component}</td><td>{row.status_class}</td><td>{row.total}</td></tr>)}</tbody>
          </table></div>}
      {data.peer_gauges.length > 0 && <MetricsList values={data.peer_gauges}/>}
      <p className="muted">Low-cardinality local counters. Peer gauges, when present, are a stored local-node snapshot, not independent-host evidence.</p>
    </>}
  </Shell>;
}

// --- record lookup ---------------------------------------------------------

export type LookupKind =
  | 'experiment' | 'feature-snapshot' | 'drift-report' | 'model-quarantine'
  | 'shadow-run' | 'shadow-comparison' | 'signal-decision' | 'signal-audit';

const LOOKUP_PATHS: Record<LookupKind, (id: string) => string> = {
  experiment: id => `/api/control-plane/experiments/${id}`,
  'feature-snapshot': id => `/api/control-plane/features/snapshots/${id}`,
  'drift-report': id => `/api/control-plane/model-drift/reports/${id}`,
  'model-quarantine': id => `/api/control-plane/model-drift/quarantines/${id}`,
  'shadow-run': id => `/api/control-plane/shadow/runs/${id}`,
  'shadow-comparison': id => `/api/control-plane/shadow/comparisons/${id}`,
  'signal-decision': id => `/api/control-plane/signals/${id}`,
  'signal-audit': id => `/api/control-plane/signals/${id}/audit`,
};
const LOOKUP_LABELS: Record<LookupKind, string> = {
  experiment: 'Experiment', 'feature-snapshot': 'Feature snapshot',
  'drift-report': 'Model-drift report', 'model-quarantine': 'Model quarantine (by model ID)',
  'shadow-run': 'Shadow run', 'shadow-comparison': 'Shadow comparison',
  'signal-decision': 'Signal decision', 'signal-audit': 'Signal decision audit',
};

/**
 * Allowlisted summary per record kind. Stored inputs, requests,
 * feature values and results are never rendered; a record claiming
 * live execution, deployment, or independent approval is rejected.
 */
export function parseLookup(
  kind: LookupKind, id: string, value: unknown,
): [string, string][] | null {
  const data = object(value);
  if (!data || data.live_execution !== false ||
      data.live_trading_authorized === true ||
      data.deployment_authorized === true ||
      data.execution_authorized === true ||
      data.independent_model_approval === true) return null;
  switch (kind) {
    case 'experiment':
      if (data.experiment_id !== id || !label(data.status) ||
          !label(data.created_at)) return null;
      return [['Experiment', id], ['Status', data.status], ['Created', data.created_at],
        ['Manifest SHA-256', shortHash(data.manifest_sha256)],
        ['Result SHA-256', shortHash(data.result_sha256)],
        ['Deployment', 'Not authorized']];
    case 'feature-snapshot': {
      if (data.snapshot_id !== id ||
          data.time_provenance_independently_verified !== false ||
          !Array.isArray(data.feature_names) || !Array.isArray(data.rows)) return null;
      return [['Snapshot', id],
        ['Features', count(data.feature_names.length)],
        ['Rows', count(data.rows.length)],
        ['Dataset SHA-256', shortHash(data.dataset_sha256)],
        ['Time provenance', 'Not independently verified']];
    }
    case 'drift-report':
      if (data.report_id !== id || !label(data.model_id) ||
          data.diagnostic_only !== true ||
          !nonNegativeInt(data.baseline_rows) ||
          !nonNegativeInt(data.candidate_rows) ||
          typeof data.quarantined !== 'boolean' ||
          !Array.isArray(data.alerts)) return null;
      return [['Report', id], ['Model', data.model_id],
        ['Baseline rows', count(data.baseline_rows)],
        ['Candidate rows', count(data.candidate_rows)],
        ['Alerts', count(data.alerts.length)],
        ['Quarantined', data.quarantined ? 'Yes' : 'No'],
        ['Independent model approval', 'Not granted (diagnostic only)']];
    case 'model-quarantine':
      if (data.model_id !== id || data.active !== true ||
          data.independent_review_required !== true ||
          !Array.isArray(data.reasons) || data.reasons.length === 0 ||
          data.reasons.length > 32 ||
          new Set(data.reasons).size !== data.reasons.length ||
          !data.reasons.every(reason => label(reason))) return null;
      return [['Model', id], ['Quarantine', 'Active'],
        ['Reasons', (data.reasons as string[]).join(', ')],
        ['Report', textValue(data.report_id)],
        ['Independent review', 'Required before release']];
    case 'shadow-run':
      if (data.run_id !== id || !decimal(data.initial_equity) ||
          !decimal(data.final_equity) || !decimal(data.pnl) ||
          !decimal(data.fees) || typeof data.risk_halted !== 'boolean' ||
          !Array.isArray(data.fills) || data.broker_orders !== 0) return null;
      return [['Shadow run', id], ['Initial equity', data.initial_equity],
        ['Final equity', data.final_equity], ['P&L (shadow)', data.pnl],
        ['Fees', data.fees], ['Fills', count(data.fills.length)],
        ['Risk halted', data.risk_halted ? 'Yes' : 'No'],
        ['Broker orders', '0 (paper-only)']];
    case 'shadow-comparison':
      if (data.comparison_id !== id || !label(data.run_id) ||
          !decimal(data.final_shadow_equity) || !decimal(data.final_paper_equity) ||
          !decimal(data.final_difference) ||
          data.independent_paper_verification !== false) return null;
      return [['Comparison', id], ['Shadow run', data.run_id],
        ['Final shadow equity', data.final_shadow_equity],
        ['Final paper equity', data.final_paper_equity],
        ['Final difference', data.final_difference],
        ['Independent paper verification', 'Not verified']];
    case 'signal-decision':
    case 'signal-audit':
      if (data.decision_id !== id || !label(data.resolved_side) ||
          !label(data.resolution_reason) ||
          typeof data.risk_override_applied !== 'boolean') return null;
      return [[kind === 'signal-audit' ? 'Signal audit' : 'Signal decision', id],
        ['Resolved side', data.resolved_side],
        ['Reason', data.resolution_reason.replaceAll('_', ' ')],
        ['Risk override', data.risk_override_applied ? 'Applied' : 'Not applied'],
        ['Decision SHA-256', shortHash(data.decision_sha256)],
        ['Execution', 'Not authorized (research record)']];
  }
}

export function RecordLookupPanel({ authorization }: { authorization: string }) {
  const [kind, setKind] = useState<LookupKind>('experiment');
  const [input, setInput] = useState('');
  const [result, setResult] = useState<[string, string][] | null>(null);
  const [message, setMessage] = useState('');
  const [loadingLookup, setLoadingLookup] = useState(false);
  const generation = useRef(0);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => {
    generation.current += 1; pending.current?.abort();
    setResult(null); setMessage(''); setLoadingLookup(false);
    return () => { generation.current += 1; pending.current?.abort(); };
  }, [authorization, kind]);

  async function lookup(event: React.FormEvent) {
    event.preventDefault();
    const id = input.trim();
    if (!id || !authorization.trim()) return;
    const current = ++generation.current;
    pending.current?.abort();
    const controller = new AbortController(); pending.current = controller;
    setResult(null); setMessage(''); setLoadingLookup(true);
    try {
      const outcome = await withRequestTimeout(async signal => {
        const response = await fetch(LOOKUP_PATHS[kind](encodeURIComponent(id)), {
          signal, cache: 'no-store',
          headers: { Authorization: authorizationHeader(authorization) },
        });
        if (response.status === 403) return { message: 'Access denied for this role.' };
        if (response.status === 404) {
          // A recorded absence is not an outage: say which one it is.
          return { message: kind === 'model-quarantine'
            ? 'No active quarantine recorded for this model.'
            : `No ${LOOKUP_LABELS[kind].toLowerCase()} recorded with this ID.` };
        }
        if (!response.ok) throw new Error('unavailable');
        const parsed = parseLookup(kind, id, await readBoundedJson(response));
        if (!parsed) throw new Error('unavailable');
        return { parsed };
      }, 12_000, controller.signal);
      if (current !== generation.current) return;
      if (outcome.message) setMessage(outcome.message);
      else if (outcome.parsed) setResult(outcome.parsed);
    } catch {
      if (current === generation.current && !controller.signal.aborted) {
        setMessage('Record lookup unavailable. Absence is not assumed.');
      }
    } finally {
      if (current === generation.current) setLoadingLookup(false);
    }
  }

  return <section className="panel dashboard-panel" aria-label="Record lookup">
    <div className="panel-head"><h2>Record lookup</h2><small>PAPER ONLY</small></div>
    {/* Not .market-query: the browser E2E (and users' muscle memory)
        treats the first .market-query select as the market provider. */}
    <form className="record-lookup-query" onSubmit={event => { void lookup(event); }}>
      <label>Record kind<select value={kind}
        onChange={event => setKind(event.target.value as LookupKind)}>
        {(Object.keys(LOOKUP_LABELS) as LookupKind[]).map(option =>
          <option key={option} value={option}>{LOOKUP_LABELS[option]}</option>)}
      </select></label>
      <label>Record ID<input value={input} maxLength={128} required
        pattern="[A-Za-z0-9._-]+" onChange={event => setInput(event.target.value)} /></label>
      <button type="submit" disabled={loadingLookup || !authorization.trim() || !input.trim()}>
        Look up record</button>
    </form>
    <p className="muted">Fetched only on request. Summary fields only — stored inputs, feature values and results are not shown.</p>
    {loadingLookup && <p role="status">Loading record…</p>}
    {message && <p role="status">{message}</p>}
    {result && <MetricsList values={result}/>}
  </section>;
}
