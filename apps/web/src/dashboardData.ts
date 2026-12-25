import { useEffect, useState } from 'react';
import { parseConnectionPreferences, type ConnectionPreferences } from './connectionPreferences';
import { pollWhenVisible } from './visibility';
import { MAX_JSON_BYTES, readBoundedJson } from './boundedJson';

export type Row = Record<string, unknown>;
export type Provider = { provider: string; mode: string; available: boolean; supported_asset_classes: string[] };
export type Dashboard = {
  schema: 'osiris.dashboard.v1'; generated_at: string; role: string;
  live_trading_authorized: false; research_access: 'allowed' | 'denied';
  network: Row; feeds: Row; paper: Row | null; risk: Row | null; pipeline: Row | null;
  portfolio?: Row | null;
  keyless_archive?: Row | null;
  peer_metrics?: Row | null;
  providers: Provider[];
  connection_options?: { version: number; preferences: ConnectionPreferences };
};
export type Bar = { symbol: string; event_time: string; available_at: string; open: number; high: number; low: number; close: number; volume: number };
export type Bars = { provider: string; symbol: string; mode: 'public' | 'synthetic' | 'sandbox'; bars: Bar[]; entitlement: string; window_start: string; window_end: string; live_execution: false };

export function object(value: unknown): Row | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Row : null;
}
export function rows(value: unknown): Row[] {
  return Array.isArray(value) ? value.flatMap(item => object(item) ? [item as Row] : []) : [];
}
export function textValue(value: unknown, fallback = 'Unavailable'): string {
  // Display text is bounded: an unbounded backend string (titles, ids,
  // summaries inside a multi-MiB body) must not become an unbounded DOM
  // node. Over-long values are unavailable, never silently truncated
  // into a different-looking label.
  return typeof value === 'string' && value.trim() && value.length <= 2000 ? value : fallback;
}
export function amount(value: unknown): string {
  // Preserve the canonical ledger's decimal precision; reject coercions/NaN/Infinity.
  // The exponent is bounded too: '1e9999' is not a balance, it is a
  // malformed/hostile payload that must not render as money.
  if (typeof value !== 'string' || value.length > 300 ||
      !/^-?\d+(?:\.\d+)?(?:[eE][+-]?\d{1,4})?$/.test(value)) return 'Unavailable';
  const exponent = /[eE]([+-]?\d+)$/.exec(value);
  if (exponent && Math.abs(Number(exponent[1])) > 100) return 'Unavailable';
  // Bound the magnitude, not just the exponent spelling: a 300-digit
  // mantissa (or 1e100) is finite text yet not a balance, and a
  // non-zero value below 1e-18 (or underflowing to 0) is dust
  // fabrication, not ledger precision. 1e15 aligns with the paper
  // signal / market gate ceiling.
  const magnitude = Number(value);
  if (!Number.isFinite(magnitude) || Math.abs(magnitude) > 1e15 ||
      (magnitude !== 0 && Math.abs(magnitude) < 1e-18) ||
      (magnitude === 0 && /[1-9]/.test(value))) return 'Unavailable';
  return value;
}
/** Cash/balance values: an unknown balance is '??', never a fabricated 0. */
export function balanceAmount(value: unknown): string {
  const text = amount(value);
  return text === 'Unavailable' ? '??' : text;
}
export function count(value: unknown): string {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? String(value) : 'Unavailable';
}
/**
 * Marker for quickstart auto-connect: the dashboard holds no token at
 * all. Requests go out with no Authorization header and the Vite dev
 * proxy injects the minted analyst token server-side (loopback only).
 * The marker itself is never sent as a credential.
 */
export const QUICKSTART_AUTO_CONNECT = '__osiris_quickstart_auto_connect__';
export function authorizationHeaders(value: string): Record<string, string> {
  return value === QUICKSTART_AUTO_CONNECT
    ? {}
    : { Authorization: authorizationHeader(value) };
}
export function authorizationHeader(value: string): string {
  // One scheme, one space, one whitespace/control-free credential.
  // Anything else (embedded newline/space, empty) is rejected before
  // fetch instead of being sent as a malformed/smuggled header; the
  // caller surfaces it as an unavailable/invalid authorization.
  const trimmed = typeof value === 'string' ? value.trim() : '';
  // The credential cap applies with and without a scheme prefix, and
  // the credential itself must be printable ASCII: control/non-ASCII
  // bytes are not a header value fetch can send, so reject them here
  // instead of surfacing as a misleading backend failure.
  const credential = /^(?:Bearer|Session) (\S+)$/.exec(trimmed)?.[1] ?? trimmed;
  if (!credential || credential === 'Bearer' || credential === 'Session' ||
      credential.length > 4096 || !/^[\x21-\x7e]+$/.test(credential)) {
    throw new Error('Invalid authorization.');
  }
  const scheme = trimmed.startsWith('Session ') ? 'Session' : 'Bearer';
  return `${scheme} ${credential}`;
}
function instant(value: unknown): number {
  return typeof value === 'string' && /(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? Date.parse(value) : NaN;
}
/**
 * Keyless archive summary (GET /control-plane/dashboard `keyless_archive`,
 * same shape as GET /control-plane/connections/keyless-archive).
 * Honest labels are mandatory: keyless public data is never licensed,
 * never relayed to peers and never authorizes live trading. A summary
 * claiming otherwise, or claiming signal use while stale / unverified /
 * empty, is rejected whole rather than rendered as usable data.
 */
export function validKeylessArchive(value: unknown): boolean {
  const a = object(value);
  if (!a || a.schema !== 'osiris.keyless-archive-summary.v1' ||
      a.licensed !== false || a.relay_to_peers_authorized !== false ||
      a.live_trading_authorized !== false ||
      (a.redistribution_authorized !== undefined && a.redistribution_authorized !== false) ||
      (a.vendor_rights_verified !== undefined && a.vendor_rights_verified !== false) ||
      (a.live_execution !== undefined && a.live_execution !== false) ||
      (a.access !== undefined && a.access !== 'keyless') ||
      typeof a.available !== 'boolean' || typeof a.chain_verified !== 'boolean' ||
      typeof a.fresh !== 'boolean' || typeof a.signals_allowed !== 'boolean' ||
      typeof a.records !== 'number' || !Number.isSafeInteger(a.records) || a.records < 0 ||
      a.available !== (a.records > 0) ||
      !['fresh', 'stale', 'unavailable'].includes(String(a.freshness_status)) ||
      a.fresh !== (a.freshness_status === 'fresh') ||
      // Backend contract: signals are allowed exactly when fresh, and
      // fresh requires a verified, non-empty archive.
      a.signals_allowed !== a.fresh ||
      (a.fresh && (!a.chain_verified || !a.available)) ||
      !Array.isArray(a.stale_series) || a.stale_series.length > 64 ||
      !a.stale_series.every(s => typeof s === 'string' && s.length <= 128) ||
      (a.fresh && a.stale_series.length > 0) ||
      !Array.isArray(a.series) || a.series.length > 64) return false;
  return a.series.every(item => {
    const s = object(item);
    return !!s && typeof s.provider === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(s.provider) &&
      typeof s.symbol === 'string' && /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$/.test(s.symbol) &&
      typeof s.bars === 'number' && Number.isSafeInteger(s.bars) && s.bars >= 0 &&
      typeof s.fresh === 'boolean' && s.stale === !s.fresh &&
      // A stale series must withhold its usable close (diagnosis only).
      (s.fresh || s.usable_close === null || s.usable_close === undefined) &&
      (s.usable_close === null || s.usable_close === undefined ||
        (typeof s.usable_close === 'number' && Number.isFinite(s.usable_close) && s.usable_close > 0));
  });
}
export function parseDashboard(value: unknown): Dashboard {
  const data = object(value);
  if (data && data.connection_options !== undefined) {
    const current = object(data.connection_options);
    if (!current || typeof current.version !== 'number' || !Number.isSafeInteger(current.version) || current.version < 0) {
      throw new Error('Invalid connection options.');
    }
    parseConnectionPreferences(current.preferences);
  }
  // Role and research_access must agree with the server RBAC contract:
  // viewer is health-only, so a viewer payload claiming research access
  // (or carrying paper/portfolio balances while denied) is rejected
  // whole rather than rendered. Canonical balances must never reach a
  // viewer even if a proxy or backend bug mixes the fields.
  const researchRoles = ['analyst', 'risk_officer', 'operator', 'security_admin'];
  if (!data || data.schema !== 'osiris.dashboard.v1' || data.live_trading_authorized !== false ||
      typeof data.role !== 'string' || !['viewer', ...researchRoles].includes(data.role) ||
      !['allowed', 'denied'].includes(String(data.research_access)) ||
      (data.research_access === 'allowed' && !researchRoles.includes(data.role)) ||
      (data.role === 'viewer' && data.research_access !== 'denied') ||
      !object(data.network) || !object(data.feeds) ||
      // Network status is the /admin/network/status projection: when it
      // names a schema it must be that schema, and it must never claim
      // live trading is authorized.
      (object(data.network)?.schema !== undefined &&
        object(data.network)?.schema !== 'osiris.admin_network_status.v1') ||
      object(data.network)?.live_trading_authorized === true ||
      // Keyless archive is research data: absent/null is tolerated for
      // older backends (panel shows unavailable), but a present summary
      // must carry the honest unlicensed/no-relay labels (above).
      (data.keyless_archive !== undefined && data.keyless_archive !== null &&
        !validKeylessArchive(data.keyless_archive)) ||
      // Provider-backed data only: a provider entry must name a unique
      // provider in a paper-safe mode (a "live" mode is rejected whole,
      // matching the backend gateway) with at least one asset class.
      !Array.isArray(data.providers) || data.providers.length > 64 ||
      new Set(data.providers.map(item => object(item)?.provider)).size !== data.providers.length ||
      !data.providers.every(item => {
        const p = object(item);
        return p && typeof p.provider === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(p.provider) &&
          ['public', 'synthetic', 'sandbox'].includes(String(p.mode)) && typeof p.available === 'boolean' &&
          Array.isArray(p.supported_asset_classes) && p.supported_asset_classes.length > 0 &&
          p.supported_asset_classes.length <= 32 &&
          new Set(p.supported_asset_classes).size === p.supported_asset_classes.length &&
          p.supported_asset_classes.every(c => typeof c === 'string' && /^[a-z][a-z0-9_-]{0,31}$/.test(c));
      }) || !Number.isFinite(instant(data.generated_at)) || instant(data.generated_at) > Date.now() + 5000 || Date.now() - instant(data.generated_at) > 60_000 ||
      (data.research_access === 'allowed' && ![data.paper, data.risk, data.pipeline].every(object)) ||
      (data.research_access === 'denied' && [data.paper, data.risk, data.pipeline, data.portfolio ?? null, data.keyless_archive ?? null].some(item => item !== null))) {
    throw new Error('Invalid or expired dashboard response.');
  }
  return data as Dashboard;
}
export function parseBars(value: unknown, provider: string, symbol: string, start: string, end: string): Bars {
  const data = object(value);
  let previous = -Infinity;
  if (!data || data.provider !== provider || data.symbol !== symbol || data.live_execution !== false ||
      !['public', 'synthetic', 'sandbox'].includes(String(data.mode)) || typeof data.entitlement !== 'string' ||
      data.window_start !== start || data.window_end !== end ||
      !Array.isArray(data.bars) || data.bars.length > 50_000 || data.bars_returned !== data.bars.length ||
      !data.bars.every(value => {
        const bar = object(value);
        if (!bar) return false;
        const stamp = instant(bar.event_time), available = instant(bar.available_at);
        const valid = bar.symbol === symbol && Number.isFinite(stamp) && Number.isFinite(available) &&
          available >= stamp && available <= Date.now() + 5000 && stamp > previous && stamp >= Date.parse(start) && stamp <= Date.parse(end) &&
          // 1e15 aligns with the market gate / paper signal ceiling:
          // 1e100 is a hostile payload, not a price or a volume.
          [bar.open, bar.high, bar.low, bar.close].every(n => typeof n === 'number' && Number.isFinite(n) && n > 0 && n <= 1e15) &&
          typeof bar.volume === 'number' && Number.isFinite(bar.volume) && bar.volume >= 0 && bar.volume <= 1e15 &&
          Number(bar.low) <= Math.min(Number(bar.open), Number(bar.close)) &&
          Number(bar.high) >= Math.max(Number(bar.open), Number(bar.close));
        previous = stamp;
        return valid;
      })) throw new Error('Invalid market bars; chart withheld.');
  return data as Bars;
}

export type SignalProvenance = {
  observedAt: string; eventTime: string; sourceMode: string; source: string;
  price: string; executionPrice: string; fillAssumption: string; maxAgeSeconds: string;
};

function timestampText(value: unknown): string {
  const stamp = instant(value);
  return typeof value === 'string' && Number.isFinite(stamp) && stamp <= Date.now() + 5000 ? value : '';
}

function labelText(value: unknown): string {
  return typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9_ ./:-]{0,80}$/.test(value) ? value : '';
}

function optionalLabel(provenance: Row, key: string, fallback = 'Unavailable'): string | null {
  if (provenance[key] === undefined) return fallback;
  return labelText(provenance[key]) || null;
}

function optionalAmount(provenance: Row, key: string): string | null {
  if (provenance[key] === undefined) return 'Unavailable';
  const text = amount(provenance[key]);
  return text === 'Unavailable' ? null : text;
}

/** Allowlisted observation fields only. Bars, scores and live quotes are not copied through. */
export function parseSignalProvenance(pipeline: unknown): SignalProvenance | null {
  const provenance = object(object(pipeline)?.provenance);
  if (!provenance || provenance.live_execution === true) return null;
  const observedAt = provenance.observed_at === undefined ? 'Unavailable' : timestampText(provenance.observed_at);
  const eventTime = provenance.event_time === undefined ? 'Unavailable' : timestampText(provenance.event_time);
  if (!observedAt || !eventTime) return null;
  if (observedAt !== 'Unavailable' && eventTime !== 'Unavailable' && Date.parse(eventTime) > Date.parse(observedAt)) return null;
  if (observedAt === 'Unavailable' && eventTime === 'Unavailable') return null;
  const sourceMode = optionalLabel(provenance, 'source_mode');
  const source = provenance.source === undefined && provenance.provider === undefined
    ? 'Unavailable' : labelText(provenance.source ?? provenance.provider);
  const price = optionalAmount(provenance, 'price');
  const executionPrice = optionalAmount(provenance, 'execution_price');
  const fillAssumption = optionalLabel(provenance, 'fill_assumption');
  const maxAgeSeconds = provenance.max_age_seconds === undefined ? 'Unavailable' : count(provenance.max_age_seconds);
  if (!sourceMode || !source || !price || !executionPrice || !fillAssumption
      || (maxAgeSeconds === 'Unavailable' && provenance.max_age_seconds !== undefined)) return null;
  return { observedAt, eventTime, sourceMode, source, price, executionPrice, fillAssumption, maxAgeSeconds };
}

export async function readApi(
  path: string, authorization: string, signal: AbortSignal,
  maxBytes: number = MAX_JSON_BYTES,
): Promise<unknown> {
  const response = await fetch(`/api/control-plane${path}`, {
    headers: authorizationHeaders(authorization), signal, cache: 'no-store',
  });
  if (!response.ok) {
    if (response.status === 401) throw new Error('Authorization expired or invalid. Reconnect in Settings.');
    if (response.status === 403) throw new Error('Access denied for this role.');
    if (response.status === 503) throw new Error('Backend or data source unavailable.');
    throw new Error(`Backend request failed (${response.status}).`);
  }
  // Bounded body: summary/status routes use the small default cap;
  // only the market-bars history route opts into the large cap.
  return readBoundedJson(response, maxBytes);
}

export function useDashboard(authorization: string) {
  const [revision, setRevision] = useState(0);
  const [state, setState] = useState<{ identity: string; data: Dashboard | null; error: string; loading: boolean; received: number }>(
    { identity: '', data: null, error: '', loading: false, received: 0 });
  const [now, setNow] = useState(Date.now());
  // The 1s clock only drives snapshot expiry; ticking it with no data
  // re-renders the whole workspace every second for nothing.
  const hasSnapshot = state.data !== null;
  useEffect(() => {
    if (!hasSnapshot) return;
    setNow(Date.now());
    return pollWhenVisible(() => setNow(Date.now()), 1000);
  }, [hasSnapshot]);
  useEffect(() => {
    if (!authorization.trim()) return;
    let active = true;
    let controller: AbortController;
    let refresh: ReturnType<typeof setTimeout>;
    let timeout: ReturnType<typeof setTimeout>;
    async function load() {
      controller = new AbortController();
      setState({ identity: authorization, data: null, error: '', loading: true, received: 0 });
      timeout = setTimeout(() => controller.abort(), 12_000);
      try {
        const data = parseDashboard(await readApi('/dashboard', authorization, controller.signal));
        if (active && !controller.signal.aborted) setState({ identity: authorization, data, error: '', loading: false, received: Date.now() });
      } catch (error) {
        if (active) setState({ identity: authorization, data: null, loading: false, received: 0,
          error: controller.signal.aborted ? 'Backend request timed out.' : error instanceof Error ? error.message : 'Backend unavailable.' });
      } finally {
        clearTimeout(timeout);
        if (active) refresh = setTimeout(function poll() {
          if (!active) return;
          // Hidden tab: defer the fetch and re-check, so a background
          // dashboard makes no requests; the 45s expiry above still
          // withholds the snapshot honestly until it refreshes.
          if (document.visibilityState === 'hidden') refresh = setTimeout(poll, 30_000);
          else void load();
        }, 30_000);
      }
    }
    void load();
    return () => { active = false; clearTimeout(refresh); clearTimeout(timeout); controller?.abort(); };
  }, [authorization, revision]);
  const current = authorization.trim() && state.identity === authorization;
  const expired = current && state.data !== null && now - state.received > 45_000;
  return {
    data: current && !expired ? state.data : null,
    error: expired ? 'Dashboard snapshot expired. Refresh to reconnect.' : current ? state.error : '',
    loading: !!current && state.loading,
    refresh: () => { setState(s => ({ ...s, data: null, error: '', loading: true })); setRevision(n => n + 1); },
  };
}
