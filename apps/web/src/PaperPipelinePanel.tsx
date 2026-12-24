import React, { useEffect, useState } from 'react';
import { authorizationHeader } from './dashboardData';
import { pollWhenVisible } from './visibility';
import { withRequestTimeout } from './requestTimeout';
import { readBoundedJson } from './boundedJson';

export type PaperPipelineStatus = {
  mode: 'offline-paper';
  live_execution: false;
  live_trading_authorized: false;
  broker_order_submitted: false;
  feed: 'valid' | 'stale' | 'missing';
  proposal: 'approved' | 'rejected' | 'none';
  risk: 'pass' | 'blocked' | 'halted';
  order: 'filled' | 'pending' | 'none';
  instrument: string;
  timestamp: string;
  source?: string;
  detail?: string;
  intent?: { side?: string; quantity?: number; reference_price?: number; status?: string } | null;
  positions?: Array<{ symbol: string; quantity: string; average_cost: string }> | null;
  cash?: string | null;
  pnl?: { realized: string; unrealized: string | null; equity: string | null } | null;
  fill_count?: number;
  reconciliation?: { passed: boolean; breaks?: string[] } | null;
  valuation_as_of?: string | null;
  valuation_warnings?: string[];
};

const MONEY = /^-?\d+(\.\d+)?$/;
const money = (value: unknown): value is string =>
  typeof value === 'string' && value.length <= 40 && MONEY.test(value);
const record = (value: unknown): Record<string, unknown> | null =>
  value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : null;
const shortText = (value: unknown, max = 200): value is string =>
  typeof value === 'string' && value.length <= max;

/**
 * Fail-closed shape check. Gate words must be exact enum values (a
 * truthy string such as reconciliation.passed="false" must never
 * unlock balances), every live flag must be exactly false, and money
 * must be canonical decimal text before any of it is rendered.
 */
export function parsePaperPipelineStatus(value: unknown): PaperPipelineStatus {
  const data = record(value);
  if (!data || data.mode !== 'offline-paper'
      || data.live_execution !== false || data.live_trading_authorized !== false
      || data.broker_order_submitted !== false
      || !['valid', 'stale', 'missing'].includes(String(data.feed))
      || !['approved', 'rejected', 'none'].includes(String(data.proposal))
      || !['pass', 'blocked', 'halted'].includes(String(data.risk))
      || !['filled', 'pending', 'none'].includes(String(data.order))
      || !shortText(data.instrument, 64) || !shortText(data.timestamp, 64)
      || (data.source !== undefined && !shortText(data.source))
      || (data.detail !== undefined && !shortText(data.detail, 500))) {
    throw new Error('invalid status');
  }
  if (data.intent != null) {
    const intent = record(data.intent);
    if (!intent
        || (intent.side !== undefined && !shortText(intent.side, 16))
        || (intent.status !== undefined && !shortText(intent.status, 64))
        || (intent.quantity !== undefined
          && !(typeof intent.quantity === 'number' && Number.isFinite(intent.quantity)))
        || (intent.reference_price !== undefined
          && !(typeof intent.reference_price === 'number' && Number.isFinite(intent.reference_price)))) {
      throw new Error('invalid status');
    }
  }
  if (data.reconciliation != null) {
    const reconciliation = record(data.reconciliation);
    if (!reconciliation || typeof reconciliation.passed !== 'boolean'
        || (reconciliation.breaks !== undefined
          && !(Array.isArray(reconciliation.breaks)
            && reconciliation.breaks.every(item => shortText(item, 128))))) {
      throw new Error('invalid status');
    }
  }
  if (data.cash != null && !money(data.cash)) throw new Error('invalid status');
  if (data.pnl != null) {
    const pnl = record(data.pnl);
    if (!pnl || !money(pnl.realized)
        || (pnl.unrealized != null && !money(pnl.unrealized))
        || (pnl.equity != null && !money(pnl.equity))) throw new Error('invalid status');
  }
  if (data.fill_count !== undefined
      && !(typeof data.fill_count === 'number' && Number.isSafeInteger(data.fill_count)
        && data.fill_count >= 0)) throw new Error('invalid status');
  if (data.positions != null) {
    if (!Array.isArray(data.positions) || !data.positions.every(item => {
      const position = record(item);
      return position && shortText(position.symbol, 64) && position.symbol.length > 0
        && money(position.quantity) && money(position.average_cost);
    })) throw new Error('invalid status');
  }
  if (data.valuation_as_of != null && !shortText(data.valuation_as_of, 64)) {
    throw new Error('invalid status');
  }
  if (data.valuation_warnings !== undefined
      && !(Array.isArray(data.valuation_warnings)
        && data.valuation_warnings.every(item => shortText(item, 200)))) {
    throw new Error('invalid status');
  }
  return data as PaperPipelineStatus;
}

/**
 * Read-only backend state, not a live broker or exchange connection.
 *
 * Authorization-gated like the dashboard snapshot: without a credential
 * this panel never fetches, so paper balances are not presented to an
 * unauthenticated or viewer session. The credential is sent as the same
 * Authorization header the control-plane reads use and is held only in
 * the caller's in-memory state. Changing or clearing it drops any
 * previously shown balances before the next fetch.
 */
export function PaperPipelinePanel({ authorization = '' }: { authorization?: string }) {
  const [status, setStatus] = useState<PaperPipelineStatus | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    setStatus(null); setError('');
    if (!authorization.trim()) return;
    let active = true;
    let pending = false;
    const controller = new AbortController();
    const refresh = async () => {
      if (pending) return;
      pending = true;
      try {
        // Bounded: without a deadline one hung response blocks every
        // later poll (pending guard) and stale balances stay shown.
        const data = await withRequestTimeout(async signal => {
          const response = await fetch('/api/paper/pipeline/status', {
            signal, cache: 'no-store',
            headers: { Authorization: authorizationHeader(authorization) },
          });
          if (!response.ok) throw new Error('backend unavailable');
          return parsePaperPipelineStatus(await readBoundedJson(response));
        }, 12_000, controller.signal);
        if (active) { setStatus(data); setError(''); }
      } catch {
        if (active && !controller.signal.aborted) { setStatus(null); setError('Backend unavailable or authorization required'); }
      } finally {
        pending = false;
      }
    };
    void refresh();
    const stopPolling = pollWhenVisible(() => { void refresh(); }, 5000);
    return () => { active = false; stopPolling(); controller.abort(); };
  }, [authorization]);
  const gates = status ? [
    ['Market Observation', status.feed],
    ['Portfolio Proposal', status.proposal],
    ['Independent Risk', status.risk],
    ['Paper Order', status.order],
  ] : [];
  return <section className="panel" aria-label="Paper pipeline">
    <div className="panel-head"><h2>Paper Trading Pipeline</h2><span className="mini-tag">BACKEND · PAPER ONLY</span></div>
    <p style={{ color: '#91a4bf', marginTop: 0 }}>{status?.detail || 'Read-only paper pipeline status · simulated fills, no broker orders'}</p>
    {error && <p role="alert">{error}</p>}
    {!authorization.trim() && <p>Paper pipeline unavailable. Connect with dashboard authorization to load backend status; no balances are shown.</p>}
    {!!authorization.trim() && !status && !error && <p>Loading backend status…</p>}
    {status && <div role="list" style={{ display: 'grid', gap: 8 }}>
      {gates.map(([label, value]) => <div role="listitem" key={label}
        style={{ display: 'flex', justifyContent: 'space-between', borderBottom: '1px solid #203451', paddingBottom: 7 }}>
        <span>{label}</span><strong>{value.toUpperCase()}</strong>
      </div>)}
    </div>}
    {status?.intent && <p>Paper intent: {status.intent.side || '—'} {status.intent.quantity ?? '—'} @ {status.intent.reference_price ?? '—'} · {status.intent.status || '—'}</p>}
    {status?.reconciliation && <p role={status.reconciliation.passed ? undefined : 'alert'}>
      Ledger reconciliation: {status.reconciliation.passed ? 'PASS' : 'FAILED'}
      {!status.reconciliation.passed && status.reconciliation.breaks?.length
        ? ` · ${status.reconciliation.breaks.join(', ')}` : ''}
    </p>}
    {status?.cash != null && status.positions && status.reconciliation?.passed === true ? <div role="group" aria-label="Paper execution ledger">
      <p>Paper cash: {status.cash} · Paper fills: {status.fill_count ?? 'Unavailable'} · Realized P&amp;L: {status.pnl?.realized ?? '—'}</p>
      <p>Unrealized P&amp;L: {status.pnl?.unrealized ?? 'Unavailable without fresh marks'} · Equity: {status.pnl?.equity ?? 'Unavailable without fresh marks'}</p>
      {status.valuation_as_of && <p>Valuation as of: {status.valuation_as_of}</p>}
      {!!status.valuation_warnings?.length && <p>Valuation: {status.valuation_warnings.join(', ')}</p>}
      {status.positions.length === 0 && <p>No open paper positions recorded.</p>}
      {status.positions.map(position => <p key={position.symbol}>{position.symbol}: {position.quantity} units · average cost {position.average_cost}</p>)}
    </div> : <p style={{ color: '#91a4bf' }}>Verified paper accounting unavailable · cash, positions and P&amp;L unavailable</p>}
    <p style={{ color: '#91a4bf' }}>Instrument: {status?.instrument || '—'} · Source: {status?.source || 'unavailable'}</p>
  </section>;
}
