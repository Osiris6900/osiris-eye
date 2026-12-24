import { useEffect, useMemo, useRef, useState } from 'react';
import { readBoundedJson } from './boundedJson';

type MechanicsModule = {
  id: string;
  name: string;
  endpoint: string;
  evidence_strength: string;
  mechanism: string;
  limitations: string[];
  sample_input: Record<string, unknown>;
};

function isModule(value: unknown): value is MechanicsModule {
  if (!value || typeof value !== 'object') return false;
  const item = value as Partial<MechanicsModule>;
  const bounded = (x: unknown, max: number) => typeof x === 'string' && x.length > 0 && x.length <= max;
  return bounded(item.id, 128) && bounded(item.name, 200)
    && typeof item.endpoint === 'string'
    && /^\/research\/market-mechanics\/[a-z-]+$/.test(item.endpoint)
    && bounded(item.evidence_strength, 100) && bounded(item.mechanism, 2000)
    && Array.isArray(item.limitations) && item.limitations.length <= 50
    && item.limitations.every(x => bounded(x, 1000))
    && !!item.sample_input && typeof item.sample_input === 'object'
    && !Array.isArray(item.sample_input)
    && JSON.stringify(item.sample_input).length <= 100_000;
}

async function readResponse(response: Response): Promise<unknown> {
  if (response.status === 401 || response.status === 403) {
    throw new Error('API access requires a valid bearer token. Enter it below and apply.');
  }
  const body = await readBoundedJson(response).catch(() => {
    throw new Error('The API did not return JSON. Check that the research API is available.');
  });
  if (!response.ok) {
    const detail = (body as { detail?: unknown } | null)?.detail;
    if (Array.isArray(detail)) {
      throw new Error(detail.slice(0, 4).map((raw: unknown) => {
        const item = raw as { loc?: unknown; msg?: unknown } | null;
        const loc = Array.isArray(item?.loc)
          ? item.loc.slice(0, 8).map((part: unknown) => String(part).slice(0, 64)).join('.') : 'Input';
        const msg = typeof item?.msg === 'string' ? item.msg.slice(0, 200) : 'invalid value';
        return `${loc}: ${msg}`;
      }).join('; '));
    }
    throw new Error(typeof detail === 'string' && detail.length <= 300
      ? detail : `API request failed (${response.status}).`);
  }
  return body;
}

const FORBIDDEN_TRUE_CLAIMS = new Set([
  'live_trading_authorized', 'live_execution', 'execution_enabled',
  'deployment_authorized', 'relay_to_peers_authorized',
  'redistribution_authorized',
]);

/**
 * A diagnostic result is rendered verbatim as JSON, so it must first
 * carry the server contract labels (research_only, execution
 * disabled) and must not smuggle a live/execution/relay claim at any
 * depth. Anything else is withheld as unavailable, never rendered
 * as a research result. Rendered size is bounded too.
 */
export function validMechanicsResult(value: unknown): boolean {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const body = value as Record<string, unknown>;
  if (body.research_only !== true || body.execution_enabled !== false) return false;
  let nodes = 0;
  const scan = (item: unknown, depth: number): boolean => {
    if (depth > 32 || ++nodes > 50_000) return false;
    if (Array.isArray(item)) return item.every(child => scan(child, depth + 1));
    if (item && typeof item === 'object') {
      return Object.entries(item as Record<string, unknown>).every(
        ([key, child]) => !(FORBIDDEN_TRUE_CLAIMS.has(key) && child === true) &&
          scan(child, depth + 1));
    }
    return typeof item !== 'number' || Number.isFinite(item);
  };
  return scan(value, 0) && JSON.stringify(value).length <= 262_144;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : 'The request could not be completed.';
}

export default function MarketMechanics() {
  const [modules, setModules] = useState<MechanicsModule[]>([]);
  const [selectedId, setSelectedId] = useState('');
  const [input, setInput] = useState('');
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogError, setCatalogError] = useState('');
  const [retry, setRetry] = useState(0);
  const [tokenDraft, setTokenDraft] = useState('');
  const [token, setToken] = useState('');
  const [pending, setPending] = useState(false);
  const [runError, setRunError] = useState('');
  const [result, setResult] = useState<unknown>(null);
  const request = useRef<AbortController | null>(null);
  const generation = useRef(0);
  const selected = modules.find(item => item.id === selectedId);

  function invalidateRun() {
    generation.current += 1;
    request.current?.abort();
    request.current = null;
    setPending(false);
    setRunError('');
    setResult(null);
  }

  useEffect(() => {
    const controller = new AbortController();
    let disposed = false;
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; controller.abort(); }, 15000);
    setCatalogLoading(true);
    setCatalogError('');
    setModules([]);
    setSelectedId('');
    setInput('');
    const headers: HeadersInit = token ? { Authorization: `Bearer ${token}` } : {};
    fetch('/api/research/market-mechanics/catalog', { signal: controller.signal, headers, cache: 'no-store' })
      .then(readResponse)
      .then(body => {
        if (disposed) return;
        const items = (body as { modules?: unknown })?.modules;
        const catalog = body as { research_only?: unknown; execution_enabled?: unknown } | null;
        if ((catalog?.research_only !== undefined && catalog.research_only !== true) ||
            (catalog?.execution_enabled !== undefined && catalog.execution_enabled !== false) ||
            !Array.isArray(items) || items.length === 0 || items.length > 200 || !items.every(isModule) ||
            new Set(items.map(item => item.id)).size !== items.length) {
          throw new Error('The API returned an invalid market mechanics catalog.');
        }
        setModules(items);
        setSelectedId(items[0].id);
        setInput(JSON.stringify(items[0].sample_input, null, 2));
      })
      .catch(error => {
        if (!disposed) setCatalogError(timedOut ? 'The API timed out. Retry when it is available.' : errorMessage(error));
      })
      .finally(() => {
        clearTimeout(timer);
        if (!disposed) setCatalogLoading(false);
      });
    return () => { disposed = true; clearTimeout(timer); controller.abort(); };
  }, [token, retry]);

  useEffect(() => () => { generation.current += 1; request.current?.abort(); }, []);

  async function runDiagnostic() {
    if (!selected) return;
    invalidateRun();
    let payload: unknown;
    try {
      if (input.length > 200_000) throw new Error('Input is too large (200k characters maximum).');
      payload = JSON.parse(input);
      if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
        throw new Error('Input must be a JSON object.');
      }
    } catch (error) {
      setRunError(`Invalid JSON input: ${errorMessage(error)}`);
      return;
    }
    const controller = new AbortController();
    request.current = controller;
    const current = generation.current;
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; controller.abort(); }, 20000);
    setPending(true);
    try {
      const response = await fetch(`/api${selected.endpoint}`, {
        method: 'POST',
        signal: controller.signal,
        headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
        cache: 'no-store',
        body: JSON.stringify(payload),
      });
      const body = await readResponse(response);
      if (!validMechanicsResult(body)) {
        throw new Error('The API returned an invalid diagnostic result; it is withheld as unavailable.');
      }
      if (generation.current === current) setResult(body);
    } catch (error) {
      if (generation.current === current) {
        setRunError(timedOut ? 'The diagnostic timed out. Retry with a smaller input.' : errorMessage(error));
      }
    } finally {
      clearTimeout(timer);
      if (generation.current === current) { setPending(false); request.current = null; }
    }
  }

  const resultJson = useMemo(() => result !== null ? JSON.stringify(result, null, 2) : '', [result]);
  return <section className="panel mechanics-panel" id="market-mechanics" aria-labelledby="mechanics-title" aria-busy={catalogLoading || pending}>
    <div className="panel-head">
      <div><h2 id="mechanics-title">Market Mechanics Lab</h2><small>OPTIONS · LIQUIDITY · INSTITUTIONAL FLOWS · CROSS-ASSET</small></div>
      <span className="mini-tag">RESEARCH ONLY</span>
    </div>
    <p className="mechanics-intro">Explore how market structure can affect price movement. Inputs start with synthetic examples; no vendor feed is connected to these diagnostics.</p>
    {catalogLoading && <p role="status" className="mechanics-status">Loading market mechanics…</p>}
    {catalogError && <div className="mechanics-error" role="alert"><p>{catalogError}</p><button type="button" onClick={() => { invalidateRun(); setRetry(value => value + 1); }}>Retry catalog</button></div>}
    {selected && <>
      <div className="mechanics-picker">
        <label htmlFor="mechanics-module">Mechanism · {modules.length} modules</label>
        <select id="mechanics-module" value={selectedId} onChange={event => {
          invalidateRun();
          const next = modules.find(item => item.id === event.target.value);
          if (next) { setSelectedId(next.id); setInput(JSON.stringify(next.sample_input, null, 2)); }
        }}>{modules.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select>
        <span className="mechanics-evidence">Evidence: {selected.evidence_strength.replace(/_/g, ' ')}</span>
      </div>
      <p className="mechanics-description">{selected.mechanism}</p>
      <details className="mechanics-limitations" open><summary>Interpretation & limitations</summary><ul>{selected.limitations.map((item, index) => <li key={index}>{item}</li>)}</ul></details>
      <div className="mechanics-workbench">
        <div className="mechanics-input">
          <label htmlFor="mechanics-input">Scenario input · editable JSON</label>
          <small id="mechanics-input-help">Synthetic example. Replace values with authorized data in the documented units.</small>
          <textarea id="mechanics-input" aria-describedby="mechanics-input-help" spellCheck={false} value={input} onChange={event => { invalidateRun(); setInput(event.target.value); }} />
          <div className="mechanics-actions">
            <button type="button" className="mechanics-run" disabled={pending} onClick={runDiagnostic}>{pending ? 'Computing…' : 'Run diagnostic'}</button>
            <button type="button" onClick={() => { invalidateRun(); setInput(JSON.stringify(selected.sample_input, null, 2)); }}>Reset example</button>
          </div>
        </div>
        <div className="mechanics-output" aria-live="polite" aria-busy={pending}>
          <h3>Diagnostic result</h3>
          {runError && <p className="mechanics-error" role="alert">{runError}</p>}
          {pending ? <p className="mechanics-status">Computing the supplied scenario…</p> : result !== null ? <pre tabIndex={0} aria-label="Diagnostic result JSON">{resultJson}</pre> : !runError && <p className="mechanics-status">Run a scenario to inspect its calculations and assumptions.</p>}
        </div>
      </div>
    </>}
    <details className="mechanics-auth"><summary>API access · optional bearer token</summary>
      <label htmlFor="mechanics-token">Token for a protected research API</label>
      <div><input id="mechanics-token" type="password" autoComplete="off" value={tokenDraft} onChange={event => setTokenDraft(event.target.value)} placeholder="Bearer token" /><button type="button" onClick={() => { invalidateRun(); const next = tokenDraft.trim().replace(/^Bearer\s+/i, ''); setToken(/^[\x21-\x7e]{1,4096}$/.test(next) ? next : ''); setTokenDraft(''); setRetry(value => value + 1); }}>Apply & load catalog</button></div>
      <small>Kept in this page's memory only. Sent to the same research API for catalog and diagnostic requests.</small>
    </details>
  </section>;
}
