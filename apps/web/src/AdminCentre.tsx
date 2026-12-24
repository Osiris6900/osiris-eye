import React, { useCallback, useEffect, useRef, useState } from 'react';
import { pollWhenVisible } from './visibility';
import { readBoundedJson } from './boundedJson';

/**
 * Authenticated read-only admin control centre (issue #180).
 *
 * Authorization is enforced server-side; this UI only presents what the API
 * returns. The bearer token lives in component state (memory) only — it is
 * never written to localStorage, cookies or the URL. Secret-shaped fields are
 * scrubbed before rendering as defense in depth. Research and paper
 * operations only: no live trading control exists here or in the API.
 */

export type JsonObject = Record<string, unknown>;
export type SectionStatus = 'idle' | 'loading' | 'ok' | 'denied' | 'error';
export type Section = { status: SectionStatus; data?: JsonObject };

export const SECTION_PATHS = {
  overview: '/admin/overview',
  monitoring: '/admin/monitoring',
  operations: '/admin/operations',
  network: '/admin/network/status',
  feeds: '/admin/feeds/status',
  paper: '/admin/paper/status',
  trading: '/admin/paper',
  risk: '/admin/risk/status',
  alerts: '/admin/alerts',
  audit: '/admin/audit',
} as const;
export type SectionKey = keyof typeof SECTION_PATHS;

// Matched against the key with separators removed, so privateKey,
// private_key, api-key and x-api-key are all caught.
const SECRET_MARKERS = [
  'token', 'secret', 'password', 'passwd', 'privatekey', 'publickey',
  'authorization', 'credential', 'apikey', 'session', 'bearer', 'cookie',
  'seed', 'mnemonic', 'hmac', 'signing', 'totp',
];

/** Recursively drop credential-shaped keys and the in-memory bearer token. */
export function scrubForDisplay(value: unknown, secret?: string, depth = 0): unknown {
  if (typeof value === 'string') {
    if (secret && secret.length >= 8 && value.includes(secret)) {
      return value.split(secret).join('[redacted]');
    }
    return value;
  }
  // Bound recursion: a deeply nested payload must not overflow the
  // stack and blank the console; over-deep subtrees are dropped.
  if (depth > 32) return null;
  // Bound fan-out as well as depth: a 2 MiB body can carry hundreds of
  // thousands of tiny array items/keys, and scrubbing/rendering all of
  // them on every poll stalls the console. Display caps only; section
  // parsers still validate the shapes they render.
  if (Array.isArray(value)) {
    // Over-cap lists are unavailable whole: silently truncating
    // would present a partial list as the complete state.
    if (value.length > 1000) return null;
    return value.map(item => scrubForDisplay(item, secret, depth + 1));
  }
  if (value && typeof value === 'object') {
    const out: JsonObject = {};
    for (const [key, item] of Object.entries(value as JsonObject).slice(0, 1000)) {
      const normalized = key.toLowerCase().replace(/[^a-z0-9]/g, '');
      if (SECRET_MARKERS.some(marker => normalized.includes(marker))) continue;
      // defineProperty so a "__proto__" key cannot mutate the
      // prototype of the object the renderers read from.
      Object.defineProperty(out, key, {
        value: scrubForDisplay(item, secret, depth + 1),
        enumerable: true, writable: true, configurable: true,
      });
    }
    return out;
  }
  return value;
}

const SAFE_ERROR_DETAILS = new Set(['admin_response_redacted']);

function errorDetail(status: number, body: unknown): string {
  if (status === 401) return 'authentication_failed';
  if (status === 503) return 'admin_not_configured';
  const detail = body && typeof body === 'object' ? (body as JsonObject).detail : undefined;
  if (typeof detail === 'string' && SAFE_ERROR_DETAILS.has(detail)) return detail;
  return `http_${status}`;
}

function textOrUnavailable(value: unknown, max = 200): string {
  return typeof value === 'string' && value.trim() && value.length <= max ? value : 'Unavailable';
}

function objectRows(value: unknown): JsonObject[] | null {
  // Any malformed row makes the whole list unavailable; silently
  // dropping it could fabricate an empty ("no flags/alerts") state.
  if (!Array.isArray(value)) return null;
  if (!value.every(item => item && typeof item === 'object' && !Array.isArray(item))) return null;
  return value as JsonObject[];
}

type AuditEntry = { recordedAt: string; role: string; action: string; decision: string; detail: string };

/**
 * GET /admin/audit (read_audit): process-memory admin decisions.
 * Fail closed as a whole: a malformed payload is "unavailable", never
 * an empty log. Only a validated empty entries array may say no
 * entries were recorded. Storage/erase claims must match the backend
 * contract exactly, so this view never implies a durable compliance
 * archive the API does not provide.
 */
function auditEntries(data: JsonObject | undefined): AuditEntry[] | null {
  if (!data || data.schema !== 'osiris.admin_audit_log.v1'
      || data.storage !== 'process_memory_bounded_1000'
      || data.erase_audit !== 'denied_for_all_roles'
      || !Array.isArray(data.entries) || data.entries.length > 100) return null;
  const entries: AuditEntry[] = [];
  for (const item of data.entries) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return null;
    const row = item as JsonObject;
    if (row.schema !== 'osiris.admin_audit_entry.v1'
        || !['allow', 'deny'].includes(String(row.decision))
        || typeof row.recorded_at !== 'string' || !/^\d{4}-\d{2}-\d{2}T/.test(row.recorded_at)
        || row.recorded_at.length > 64
        || textOrUnavailable(row.role, 64) === 'Unavailable'
        || textOrUnavailable(row.action, 128) === 'Unavailable'
        || (row.detail !== undefined && row.detail !== ''
          && textOrUnavailable(row.detail, 200) === 'Unavailable')) return null;
    entries.push({
      recordedAt: row.recorded_at, role: row.role as string,
      action: row.action as string, decision: row.decision as string,
      detail: typeof row.detail === 'string' ? row.detail : '',
    });
  }
  return entries;
}

function countText(value: unknown): string {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? String(value) : 'Unavailable';
}

function boolText(value: unknown): string {
  return typeof value === 'boolean' ? String(value) : 'Unavailable';
}

function moneyText(value: unknown): string {
  return typeof value === 'string' && /^-?\d+(\.\d+)?$/.test(value) && value.length <= 40
    ? value
    : 'Unavailable';
}

/** Cash/balance rows: an unknown balance is '??', never a fabricated 0. */
function balanceText(value: unknown): string {
  const text = moneyText(value);
  return text === 'Unavailable' ? '??' : text;
}

function countOrUnavailable(outbox: JsonObject | undefined, key: string): string {
  if (!outbox || outbox.configured !== true || outbox.available !== true) return 'Unavailable';
  const value = outbox[key];
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? String(value) : 'Unavailable';
}

function rejectionReasons(
  outbox: JsonObject | undefined,
): Array<{ reason: string; count: number }> | null {
  if (!outbox || outbox.available !== true || !Array.isArray(outbox.rejection_reasons)) return null;
  const reasons: Array<{ reason: string; count: number }> = [];
  for (const item of outbox.rejection_reasons) {
    if (!item || typeof item !== 'object') return null;
    const row = item as JsonObject;
    if (typeof row.reason !== 'string' || typeof row.count !== 'number'
      || !Number.isSafeInteger(row.count) || row.count < 0) return null;
    if (!/^[a-z0-9_:-]{1,80}$/.test(row.reason)) return null;
    reasons.push({ reason: row.reason, count: row.count });
  }
  return reasons;
}

const NODE_UNAVAILABLE_COPY: Record<string, string> = {
  not_configured: 'Local node health is not configured. No live peer count is shown.',
  invalid_port: 'Local node health port is invalid. No live peer count is shown.',
  health_http_error: 'Local node health returned an error. No live peer count is shown.',
  health_payload_too_large: 'Local node health payload was rejected. No live peer count is shown.',
  health_unreachable_or_invalid: 'Local node health could not be read. No live peer count is shown.',
};

const PEER_METRIC_COUNTERS = [
  'connections', 'disconnects', 'published_messages',
  'cryptographically_verified_receipts', 'unconfirmed_timeouts',
] as const;

const PEER_METRICS_COPY: Record<string, string> = {
  not_configured: 'Per-peer metrics are not configured. No delivery or latency counts are shown.',
  invalid_port: 'Per-peer metrics port is invalid. No delivery or latency counts are shown.',
  peer_metrics_http_error: 'Per-peer metrics returned an error. No delivery or latency counts are shown.',
  peer_metrics_payload_too_large: 'Per-peer metrics payload was rejected. No delivery or latency counts are shown.',
  peer_metrics_unreachable_or_invalid: 'Per-peer metrics could not be read. No delivery or latency counts are shown.',
  invalid_peer_metrics_contract: 'Per-peer metrics failed validation. No delivery or latency counts are shown.',
  invalid_peer_metrics_shape: 'Per-peer metrics failed validation. No delivery or latency counts are shown.',
  invalid_peer_metrics_identity: 'Per-peer metrics failed validation. No delivery or latency counts are shown.',
  invalid_peer_metrics_counter: 'Per-peer metrics failed validation. No delivery or latency counts are shown.',
  invalid_peer_latency_history: 'Per-peer metrics failed validation. No delivery or latency counts are shown.',
  invalid_peer_latency_sample: 'Per-peer metrics failed validation. No delivery or latency counts are shown.',
  peer_metrics_invariant_failed: 'Per-peer metrics failed validation. No delivery or latency counts are shown.',
};

type PeerMetricRow = {
  id: string;
  connected: boolean;
  connections: number;
  disconnects: number;
  published_messages: number;
  cryptographically_verified_receipts: number;
  unconfirmed_timeouts: number;
  latestLatencyMs: number | null;
  samples: number;
};

function peerTelemetryLabel(value: unknown): string {
  if (value === 'local_node_peer_metrics') return 'Local verified-receipt metrics';
  if (value === 'local_node_loopback_health') return 'Local node health only';
  if (value === 'identity_enrollment_not_live_sessions') return 'Enrollment registry only';
  return 'Unavailable';
}

function peerMetricsUnavailableCopy(metrics: JsonObject | undefined): string {
  const reason = typeof metrics?.reason === 'string' ? metrics.reason : '';
  return PEER_METRICS_COPY[reason]
    || 'Per-peer metrics unavailable. No delivery or latency counts are shown.';
}

/** Render only a validated local snapshot. A bad row hides the whole table. */
function localPeerRows(metrics: JsonObject | undefined): PeerMetricRow[] | null {
  if (!metrics || metrics.status !== 'observed' || metrics.scope !== 'local-node-process') return null;
  if (metrics.latency_kind !== 'verified_receipt_admission_ack') return null;
  if (metrics.independent_host_provenance_verified !== false) return null;
  if (metrics.authenticated_or_attested !== false || metrics.live_trading_authorized !== false) return null;
  if (!Array.isArray(metrics.peers)) return null;
  const rows: PeerMetricRow[] = [];
  for (const item of metrics.peers) {
    if (!item || typeof item !== 'object') return null;
    const peer = item as JsonObject;
    if (typeof peer.peer_id !== 'string' || !/^[1-9A-HJ-NP-Za-km-z]{1,128}$/.test(peer.peer_id)) return null;
    if (typeof peer.connected !== 'boolean') return null;
    const counters: Record<string, number> = {};
    for (const key of PEER_METRIC_COUNTERS) {
      const value = peer[key];
      if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) return null;
      counters[key] = value;
    }
    if (!Array.isArray(peer.latency_history) || peer.latency_history.length > 60) return null;
    let previous = -1;
    let latest: number | null = null;
    for (const sample of peer.latency_history) {
      if (!sample || typeof sample !== 'object') return null;
      const row = sample as JsonObject;
      const elapsed = row.elapsed_ms;
      const latency = row.receipt_latency_ms;
      if (typeof elapsed !== 'number' || typeof latency !== 'number') return null;
      if (!Number.isInteger(elapsed) || !Number.isInteger(latency) || elapsed < 0 || latency < 0) return null;
      if (elapsed < previous) return null;
      previous = elapsed;
      latest = latency;
    }
    if (peer.connected && counters.connections < 1) return null;
    if (counters.cryptographically_verified_receipts + counters.unconfirmed_timeouts
      > counters.published_messages) return null;
    rows.push({
      id: peer.peer_id,
      connected: peer.connected,
      connections: counters.connections,
      disconnects: counters.disconnects,
      published_messages: counters.published_messages,
      cryptographically_verified_receipts: counters.cryptographically_verified_receipts,
      unconfirmed_timeouts: counters.unconfirmed_timeouts,
      latestLatencyMs: latest,
      samples: peer.latency_history.length,
    });
  }
  if (typeof metrics.peer_count === 'number' && metrics.peer_count !== rows.length) return null;
  return rows;
}

const PAPER_MODES: Record<string, string> = {
  'synthetic-paper-only': 'synthetic paper only',
  paper_only: 'paper only',
};

const PAPER_SOURCES: Record<string, string> = {
  legacy_synthetic: 'Legacy synthetic account',
  canonical_execution: 'Paper execution account',
};

const OPEN_ORDER_REASONS: Record<string, string> = {
  not_stored: 'Open orders are not stored.',
  account_unavailable: 'Open orders are unavailable.',
  unavailable: 'Open orders are unavailable.',
};

const PEER_UNAVAILABLE_COPY: Record<string, string> = {
  not_configured: 'Identity registry is not configured. No peer list is shown.',
  registry_file_absent: 'Identity registry file is absent. No peer list is shown.',
  registry_schema_absent: 'Identity registry has no enrolled-node table.',
  registry_unreadable: 'Identity registry could not be read.',
  unavailable_in_quant_api_process: 'Peer count is not measured in this process, so none is shown.',
};

function peerUnavailableCopy(health: JsonObject | undefined): string {
  const reason = typeof health?.reason === 'string' ? health.reason : 'unavailable_in_quant_api_process';
  return PEER_UNAVAILABLE_COPY[reason] ?? 'Peer registry unavailable. No peer list is shown.';
}

function nodeUnavailableCopy(node: JsonObject | undefined): string {
  const reason = typeof node?.reason === 'string' ? node.reason : 'not_configured';
  return NODE_UNAVAILABLE_COPY[reason] ?? 'Local node health could not be read. No live peer count is shown.';
}

const TRUST_LABELS: Record<string, string> = {
  trusted: 'trusted',
  public_untrusted: 'public untrusted',
  unclassified: 'unclassified',
};

function peerNodes(
  health: JsonObject | undefined,
): Array<{ id: string; trust: string; enrolled: string }> | null {
  if (!health || health.status !== 'enrolled_registry' || !Array.isArray(health.nodes)) return null;
  const nodes: Array<{ id: string; trust: string; enrolled: string }> = [];
  for (const item of health.nodes) {
    if (!item || typeof item !== 'object') return null;
    const row = item as JsonObject;
    if (typeof row.node_id !== 'string' || !/^[0-9a-f]{64}$/.test(row.node_id)) return null;
    const trust = typeof row.trust_level === 'string' ? TRUST_LABELS[row.trust_level] : undefined;
    if (!trust) return null;
    const enrolled = typeof row.enrolled_at === 'string' && /^\d{4}-\d{2}-\d{2}T/.test(row.enrolled_at)
      ? row.enrolled_at
      : 'time unavailable';
    nodes.push({ id: row.node_id, trust, enrolled });
  }
  return nodes;
}

function registryCount(health: JsonObject | undefined, key: string): string {
  if (!health || health.status !== 'enrolled_registry') return 'Unavailable';
  const value = health[key];
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? String(value) : 'Unavailable';
}

function fillRows(
  paper: JsonObject | undefined,
): Array<{ side: string; symbol: string; quantity: string; price: string }> | null {
  if (!paper || !Array.isArray(paper.recent_fills)) return null;
  const fills: Array<{ side: string; symbol: string; quantity: string; price: string }> = [];
  for (const item of paper.recent_fills) {
    if (!item || typeof item !== 'object') return null;
    const row = item as JsonObject;
    if (row.side !== 'BUY' && row.side !== 'SELL') return null;
    if (typeof row.symbol !== 'string' || !SYMBOL_TEXT.test(row.symbol)) return null;
    if (!moneyOk(row.quantity) || !moneyOk(row.price)) return null;
    fills.push({ side: row.side, symbol: row.symbol, quantity: row.quantity, price: row.price });
  }
  return fills;
}

async function fetchSection(
  apiBase: string, path: string, token: string, signal?: AbortSignal,
): Promise<Section> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 15_000);
  const onAbort = () => controller.abort();
  signal?.addEventListener('abort', onAbort, { once: true });
  try {
    const response = await fetch(`${apiBase}${path}`, {
      headers: { Authorization: `Bearer ${token}` },
      // Authenticated balances/alerts must never land in an HTTP cache.
      cache: 'no-store',
      signal: controller.signal,
    });
    if (response.status === 403) return { status: 'denied' };
    if (!response.ok) {
      let body: unknown = null;
      try { body = await readBoundedJson(response); } catch { body = null; }
      return { status: 'error', data: { detail: errorDetail(response.status, body) } };
    }
    const body: unknown = await readBoundedJson(response);
    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      return { status: 'error', data: { detail: 'invalid_admin_response' } };
    }
    return { status: 'ok', data: scrubForDisplay(body, token) as JsonObject };
  } catch {
    return { status: 'error', data: { detail: 'backend_unavailable' } };
  } finally {
    clearTimeout(timeout);
    signal?.removeEventListener('abort', onAbort);
  }
}

function Denied() {
  return <p role="note" className="notice">Access denied for this role.</p>;
}
function SectionError({ detail }: { detail?: string }) {
  return <p role="alert" className="notice">Section unavailable: {detail || 'unknown error'}</p>;
}

function PeerHealthSummary({ health }: { health: JsonObject | undefined }) {
  if (!health || health.status !== 'enrolled_registry') {
    return <p className="muted">{peerUnavailableCopy(health)}</p>;
  }
  return <>
    <p className="muted">Enrollment counts only. This is not a live session or health probe.</p>
    <div className="settings">
      <div className="setting"><span>Enrolled nodes</span><span>{registryCount(health, 'peer_count')}</span></div>
      <div className="setting"><span>Trusted</span><span>{registryCount(health, 'trusted_count')}</span></div>
      <div className="setting"><span>Public untrusted</span><span>{registryCount(health, 'public_untrusted_count')}</span></div>
      <div className="setting"><span>Unclassified</span><span>{registryCount(health, 'unclassified_count')}</span></div>
      <div className="setting"><span>Omitted</span><span>{registryCount(health, 'omitted_count')}</span></div>
    </div>
    {health.nodes_truncated === true && <p className="muted">The enrolled count includes nodes beyond the registry list limit.</p>}
  </>;
}

function NodeStatusPanel({ node }: { node: JsonObject | undefined }) {
  if (!node || node.status !== 'observed') {
    return <p className="muted">{nodeUnavailableCopy(node)}</p>;
  }
  return <>
    <p className="muted">One local loopback health response. This is not a network-wide peer count and not an authenticated attestation.</p>
    <div className="settings">
      <div className="setting"><span>Ready</span><span>{boolText(node.ready)}</span></div>
      <div className="setting"><span>Ingestion enabled</span><span>{boolText(node.ingestion_enabled)}</span></div>
      <div className="setting"><span>Connected peers (local node)</span><span>{countText(node.connected_peers)}</span></div>
      <div className="setting"><span>Bootstrap peers connected</span><span>{countText(node.bootstrap_peers_connected)}</span></div>
      <div className="setting"><span>Bootstrap peers configured</span><span>{countText(node.bootstrap_peers_total)}</span></div>
      <div className="setting"><span>Relay configured</span><span>{boolText(node.relay_configured)}</span></div>
      <div className="setting"><span>Relay reservations</span><span>{countText(node.relay_reservations)}</span></div>
      <div className="setting"><span>Relays configured</span><span>{countText(node.relays_total)}</span></div>
      <div className="setting"><span>Uptime seconds</span><span>{countText(node.uptime_seconds)}</span></div>
    </div>
  </>;
}

function PaperOperations({ paper }: { paper: JsonObject | null }) {
  const status = typeof paper?.status === 'string' ? paper.status : 'unavailable';
  if (status === 'permission_denied') return <Denied />;
  if (status === 'not_initialized') {
    return <p className="muted">Paper ledger not initialized. Cash, positions and P&amp;L are unavailable.</p>;
  }
  if (status === 'reconciliation_unavailable') {
    return <p role="note">Paper account reconciliation unavailable or failed. Balances, positions and P&amp;L are unavailable.</p>;
  }
  if (status !== 'available' || !paper) {
    return <p className="muted">Paper operations unavailable. Balances are not shown.</p>;
  }
  const source = PAPER_SOURCES[String(paper.source_ledger)] ?? 'Paper source unavailable';
  const mode = PAPER_MODES[String(paper.mode)] ?? 'Unavailable';
  const openReason = typeof paper.open_orders_reason === 'string'
    ? OPEN_ORDER_REASONS[paper.open_orders_reason]
    : undefined;
  return <>
    <p className="muted">{source}. Read-only paper operations. No live order can be placed here.</p>
    <div className="settings">
      <div className="setting"><span>Mode</span><span>{mode}</span></div>
      <div className="setting"><span>Cash</span><span>{balanceText(paper.cash)}</span></div>
      <div className="setting"><span>Positions</span><span>{countText(paper.position_count)}</span></div>
      <div className="setting"><span>Paper fills</span><span>{countText(paper.fill_count)}</span></div>
      <div className="setting"><span>Open orders</span><span>{countText(paper.open_order_count)}</span></div>
      <div className="setting"><span>Realized P&amp;L</span><span>{moneyText(paper.realized_pnl)}</span></div>
      <div className="setting"><span>Unrealized P&amp;L</span><span>{paper.unrealized_pnl == null ? 'Unavailable without marks' : moneyText(paper.unrealized_pnl)}</span></div>
      <div className="setting"><span>Equity</span><span>{paper.equity == null ? 'Unavailable without marks' : moneyText(paper.equity)}</span></div>
      <div className="setting"><span>Paper execution halt</span><span>{boolText(paper.kill_switch_active)}</span></div>
      <div className="setting"><span>Live trading authorized</span><span>{paper.live_trading_authorized === false ? 'false' : 'Unavailable'}</span></div>
    </div>
    {openReason && <p className="muted">{openReason}</p>}
  </>;
}

const VERSION_TEXT = /^[A-Za-z0-9][A-Za-z0-9.+-]{0,40}$/;
const SYMBOL_TEXT = /^[A-Z0-9][A-Z0-9._-]{0,31}$/;

const NODE_STATUS_LABELS: Record<string, string> = {
  enrolled: 'enrolled',
  ready: 'ready',
  not_ready: 'not ready',
  unavailable: 'unavailable',
};

const PAPER_HALT_LABELS: Record<string, string> = {
  halted: 'Halted',
  clear: 'Clear',
  not_stored: 'Not stored on this paper ledger',
  unavailable: 'Unavailable',
  permission_denied: 'Access denied',
};

const DAILY_LOSS_LABELS: Record<string, string> = {
  clear: 'Clear',
  limit_reached: 'Limit reached',
  not_stored: 'Not stored on this paper ledger',
  not_initialized: 'Paper ledger not initialized',
  reconciliation_unavailable: 'Unavailable until reconciliation passes',
  permission_denied: 'Access denied',
  unavailable: 'Unavailable',
};

function timeText(value: unknown): string {
  return typeof value === 'string' && /^\d{4}-\d{2}-\d{2}T/.test(value) ? value : 'Unavailable';
}

function versionText(value: unknown): string {
  return typeof value === 'string' && VERSION_TEXT.test(value) ? value : 'Unavailable';
}

function enrolledCount(nodes: JsonObject | undefined): string {
  if (!nodes || nodes.status !== 'enrolled_registry') return 'Unavailable';
  const value = nodes.enrolled_count;
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? String(value) : 'Unavailable';
}

const ORDER_ID_TEXT = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const MONEY_TEXT = /^-?\d+(\.\d+)?$/;
const BOOK_FLAG_MESSAGES: Record<string, string> = {
  ingestion_disabled: 'P2P ingestion kill switch is disabled',
  paper_ledger_uninitialized: 'Paper ledger is not initialized; cash, positions and P&L unavailable',
  paper_reconciliation_failed: 'Paper account reconciliation failed; accounting unavailable',
  paper_execution_halted: 'Paper execution kill switch is active',
};
const LIMIT_FIELDS: Array<[string, string]> = [
  ['max_order_notional', 'Max order notional'],
  ['max_position_notional', 'Max position notional'],
  ['max_daily_loss', 'Max daily loss'],
  ['max_gross_exposure', 'Max gross exposure'],
];
const ORDER_REASONS: Record<string, string> = {
  not_stored: 'Orders are not stored on this paper ledger.',
  account_unavailable: 'Orders are unavailable.',
  unavailable: 'Orders are unavailable.',
};
const LIMIT_REASONS: Record<string, string> = {
  not_stored: 'Risk limits are not stored on this paper ledger.',
  not_initialized: 'Risk limits are unavailable until the paper account is initialized.',
  reconciliation_unavailable: 'Risk limits are unavailable until reconciliation passes.',
  unavailable: 'Risk limits are unavailable.',
  account_unavailable: 'Risk limits are unavailable.',
};

function moneyOk(value: unknown): value is string {
  return typeof value === 'string' && value.length <= 40 && MONEY_TEXT.test(value);
}

function bookPositions(value: unknown): Array<{ symbol: string; quantity: string; average: string }> | null {
  if (!Array.isArray(value)) return null;
  const rows = [];
  for (const item of value) {
    if (!item || typeof item !== 'object') return null;
    const row = item as JsonObject;
    if (typeof row.symbol !== 'string' || !SYMBOL_TEXT.test(row.symbol)) return null;
    if (!moneyOk(row.quantity) || !moneyOk(row.average_cost)) return null;
    rows.push({ symbol: row.symbol, quantity: row.quantity, average: row.average_cost });
  }
  return rows;
}

type BookOrder = {
  id: string; side: string; symbol: string; state: string;
  quantity: string; price: string | null; leaves: string | null;
};

function bookOrders(value: unknown): BookOrder[] | null {
  if (!Array.isArray(value)) return null;
  const rows: BookOrder[] = [];
  for (const item of value) {
    if (!item || typeof item !== 'object') return null;
    const row = item as JsonObject;
    if (typeof row.client_order_id !== 'string' || !ORDER_ID_TEXT.test(row.client_order_id)) return null;
    if (typeof row.symbol !== 'string' || !SYMBOL_TEXT.test(row.symbol)) return null;
    if (row.side !== 'BUY' && row.side !== 'SELL') return null;
    if (typeof row.state !== 'string' || !/^[a-z_]{1,32}$/.test(row.state)) return null;
    if (!moneyOk(row.quantity)) return null;
    if (row.price != null && !moneyOk(row.price)) return null;
    if (row.leaves_quantity != null && !moneyOk(row.leaves_quantity)) return null;
    rows.push({
      id: row.client_order_id,
      side: row.side,
      symbol: row.symbol,
      state: row.state,
      quantity: row.quantity,
      price: moneyOk(row.price) ? row.price : null,
      leaves: moneyOk(row.leaves_quantity) ? row.leaves_quantity : null,
    });
  }
  return rows;
}

function bookFlags(value: unknown): Array<{ kind: string; message: string }> | null {
  if (!Array.isArray(value)) return null;
  const flags: Array<{ kind: string; message: string }> = [];
  for (const item of value) {
    if (!item || typeof item !== 'object') return null;
    const row = item as JsonObject;
    if (typeof row.kind !== 'string' || typeof row.message !== 'string') return null;
    // An unrecognised flag is still a flag: dropping it would
    // fabricate an all-clear book.
    if (BOOK_FLAG_MESSAGES[row.kind] !== row.message) return null;
    flags.push({ kind: row.kind, message: row.message });
  }
  return flags;
}

function openPositionRows(
  paper: JsonObject,
): Array<{ symbol: string; quantity: string; average: string }> | null {
  if (!Array.isArray(paper.open_positions)) return null;
  const positions: Array<{ symbol: string; quantity: string; average: string }> = [];
  for (const item of paper.open_positions) {
    if (!item || typeof item !== 'object') return null;
    const row = item as JsonObject;
    if (typeof row.symbol !== 'string' || !SYMBOL_TEXT.test(row.symbol)) return null;
    if (typeof row.quantity !== 'string' || typeof row.average_cost !== 'string') return null;
    if (!/^-?\d+(\.\d+)?$/.test(row.quantity) || !/^-?\d+(\.\d+)?$/.test(row.average_cost)) return null;
    if (row.quantity.length > 40 || row.average_cost.length > 40) return null;
    positions.push({ symbol: row.symbol, quantity: row.quantity, average: row.average_cost });
  }
  return positions;
}

function OperationsNodes({ nodes }: { nodes: JsonObject | undefined }) {
  if (!nodes || typeof nodes !== 'object') return <p className="muted">Node status unavailable.</p>;
  const local = nodes.local && typeof nodes.local === 'object' ? nodes.local as JsonObject : undefined;
  const enrolled = Array.isArray(nodes.nodes) ? nodes.nodes as JsonObject[] : null;
  const shown = enrolled === null ? null : enrolled.flatMap(node => {
    const id = typeof node.node_id === 'string' && /^[0-9a-f]{64}$/.test(node.node_id) ? node.node_id : '';
    const trust = typeof node.trust_level === 'string' ? TRUST_LABELS[node.trust_level] : undefined;
    if (!id || !trust || node.status !== 'enrolled') return [null];
    return [{ id, trust, seen: timeText(node.last_seen_at), version: versionText(node.version) }];
  });
  const shownNodes = shown !== null && shown.every(node => node !== null)
    ? shown as Array<{ id: string; trust: string; seen: string; version: string }>
    : null;
  return <>
    <h3>Local node</h3>
    {!local || local.status === 'unavailable'
      ? <p className="muted">{nodeUnavailableCopy(local)}</p>
      : <>
        <p className="muted">Loopback health for this process. Last seen is the time of this read, not the node clock. This is not an attested network census.</p>
        <div className="settings">
          <div className="setting"><span>Status</span><span>{NODE_STATUS_LABELS[String(local.status)] ?? 'Unavailable'}</span></div>
          <div className="setting"><span>Last seen</span><span>{timeText(local.last_seen_at)}</span></div>
          <div className="setting"><span>Version</span><span>{versionText(local.version)}</span></div>
        </div>
      </>}
    <h3>Enrolled nodes</h3>
    {nodes.status !== 'enrolled_registry' ? <p className="muted">{peerUnavailableCopy(nodes)}</p> : <>
      <p className="muted">Identity enrollment only. Last seen is the last enrollment or re-enrollment, not a live session. Software version is not recorded.</p>
      <div className="settings">
        <div className="setting"><span>Enrolled nodes</span><span>{enrolledCount(nodes)}</span></div>
      </div>
      {nodes.nodes_truncated === true && <p className="muted">Node list truncated. The enrolled count includes nodes that are not shown.</p>}
      {shownNodes === null && <p className="muted">Node list unavailable.</p>}
      {shownNodes?.map(node => <p key={node.id} className="muted">{node.trust} · enrolled · {node.id} · last seen {node.seen} · version {node.version}</p>)}
      {enrolled?.length === 0 && <p className="muted">No enrolled nodes.</p>}
    </>}
  </>;
}

function PaperTradingOperations({ paper }: { paper: JsonObject | null }) {
  if (!paper) return <p className="muted">Paper trading status unavailable.</p>;
  const kill = paper.kill_switch && typeof paper.kill_switch === 'object' ? paper.kill_switch as JsonObject : {};
  const ingestion = kill.ingestion_enabled === true ? 'Enabled' : kill.ingestion_enabled === false ? 'Disabled' : 'Unavailable';
  const status = typeof paper.status === 'string' ? paper.status : 'unavailable';
  const gate = paper.daily_loss_gate && typeof paper.daily_loss_gate === 'object' ? paper.daily_loss_gate as JsonObject : {};
  const halt = typeof kill.paper_execution_state === 'string' ? PAPER_HALT_LABELS[kill.paper_execution_state] : undefined;
  const gateState = typeof gate.state === 'string' ? DAILY_LOSS_LABELS[gate.state] : undefined;
  const positions = openPositionRows(paper);
  return <>
    <p className="muted">Paper only. This view does not place orders or change the kill switch.</p>
    <div className="settings">
      <div className="setting"><span>Ingestion</span><span>{ingestion}</span></div>
      {status !== 'permission_denied' && <>
        <div className="setting"><span>Paper execution halt</span><span>{halt ?? 'Unavailable'}</span></div>
        <div className="setting"><span>Daily loss gate</span><span>{gateState ?? 'Unavailable'}</span></div>
        {/* Balances only for an available account: a denied, unknown or
            unreconciled status must not surface gate amounts that a
            malformed payload happens to carry. */}
        <div className="setting"><span>Realized P&amp;L</span><span>{status === 'available' && gate.realized_pnl != null ? moneyText(gate.realized_pnl) : 'Unavailable'}</span></div>
        <div className="setting"><span>Unrealized P&amp;L used for loss gate</span><span>{status !== 'available' ? 'Unavailable' : gate.unrealized_pnl == null ? 'Unavailable without fresh marks' : moneyText(gate.unrealized_pnl)}</span></div>
        <div className="setting"><span>P&amp;L used for loss gate</span><span>{status === 'available' && gate.adverse_daily_pnl != null ? moneyText(gate.adverse_daily_pnl) : 'Unavailable'}</span></div>
        <div className="setting"><span>Daily loss limit</span><span>{status === 'available' && gate.limit != null ? moneyText(gate.limit) : 'Unavailable'}</span></div>
      </>}
      <div className="setting"><span>Live trading authorized</span><span>{paper.live_trading_authorized === false ? 'false' : 'Unavailable'}</span></div>
    </div>
    {status === 'permission_denied' && <Denied />}
    {status === 'not_initialized' && <p className="muted">Paper ledger not initialized. Open positions and the daily loss gate are unavailable.</p>}
    {status === 'reconciliation_unavailable' && <p role="note">Paper account reconciliation unavailable or failed. Open positions and the daily loss gate are unavailable.</p>}
    {status !== 'permission_denied' && status !== 'not_initialized' && status !== 'reconciliation_unavailable' && status !== 'available' &&
      <p className="muted">Paper trading status unavailable. Positions are not shown.</p>}
    {status === 'available' && <>
      <h3>Open paper positions</h3>
      {paper.positions_truncated === true && <p className="muted">Position list truncated. The count includes positions that are not shown.</p>}
      {positions?.map(row => <p key={row.symbol} className="muted">{row.symbol}: {row.quantity} units · average cost {row.average}</p>)}
      {positions?.length === 0 && <p className="muted">No open paper positions.</p>}
      {positions === null && <p className="muted">Open paper positions unavailable.</p>}
    </>}
  </>;
}

function BookOrderList({ title, orders, reason, truncated, empty }: {
  title: string;
  orders: unknown;
  reason: unknown;
  truncated: unknown;
  empty: string;
}) {
  const reasonText = typeof reason === 'string' ? ORDER_REASONS[reason] : undefined;
  if (reasonText) return <p className="muted">{title}: {reasonText}</p>;
  const rows = bookOrders(orders);
  if (rows === null) return <p className="muted">{title} unavailable.</p>;
  return <>
    <h3>{title}</h3>
    {truncated === true && <p className="muted">Order list truncated. The count includes orders that are not shown.</p>}
    {rows.map(order => <p key={`${order.id}-${order.state}`} className="muted">
      {order.side} {order.symbol} {order.quantity}{order.price ? ` @ ${order.price}` : ''} · {order.state}
      {order.leaves ? ` · leaves ${order.leaves}` : ''}
    </p>)}
    {rows.length === 0 && <p className="muted">{empty}</p>}
  </>;
}

function PaperTradingBook({ book }: { book: JsonObject | undefined }) {
  if (!book) return <p className="muted">Paper trading view unavailable. Positions are not shown.</p>;
  const status = typeof book.status === 'string' ? book.status : 'unavailable';
  const kill = book.kill_switch && typeof book.kill_switch === 'object' ? book.kill_switch as JsonObject : {};
  const limits = book.risk_limits && typeof book.risk_limits === 'object' ? book.risk_limits as JsonObject : {};
  const exposure = book.marked_exposure && typeof book.marked_exposure === 'object'
    ? book.marked_exposure as JsonObject : {};
  const halt = typeof kill.paper_execution_state === 'string' ? PAPER_HALT_LABELS[kill.paper_execution_state] : undefined;
  const limitState = typeof limits.status === 'string' ? limits.status : 'unavailable';
  const limitValues = limits.limits && typeof limits.limits === 'object' ? limits.limits as JsonObject : null;
  const ingestion = kill.ingestion_enabled === true ? 'Enabled' : kill.ingestion_enabled === false ? 'Disabled' : 'Unavailable';
  const positions = status === 'available' ? bookPositions(book.positions) : null;
  const flags = bookFlags(book.risk_flags);
  const exposureLabel = status !== 'available'
    ? 'Unavailable'
    : exposure.status === 'mark_to_market'
      ? moneyText(exposure.market_value)
      : exposure.status === 'unavailable_without_marks'
        ? 'Unavailable without marks'
        : 'Unavailable';
  return <>
    <p className="muted">Paper only. This view does not place orders or change risk limits or the kill switch.</p>
    <div className="settings">
      <div className="setting"><span>Ingestion</span><span>{ingestion}</span></div>
      <div className="setting"><span>Paper execution halt</span><span>{halt ?? 'Unavailable'}</span></div>
      <div className="setting"><span>Risk gate</span><span>{book.risk_gate === 'enforced' ? 'enforced' : 'Unavailable'}</span></div>
      <div className="setting"><span>Marked exposure</span><span>{exposureLabel}</span></div>
      <div className="setting"><span>Cost basis</span><span>{status !== 'available' || exposure.cost_basis_gross == null ? 'Unavailable' : moneyText(exposure.cost_basis_gross)}</span></div>
      <div className="setting"><span>Live trading authorized</span><span>{book.live_trading_authorized === false ? 'false' : 'Unavailable'}</span></div>
    </div>
    {status === 'available' && limitState === 'available' && limitValues ? LIMIT_FIELDS.map(([key, label]) => (
      <div className="setting" key={key}><span>{label}</span><span>{moneyText(limitValues[key])}</span></div>
    )) : <p className="muted">{LIMIT_REASONS[limitState] ?? 'Risk limits are unavailable.'}</p>}
    {flags === null
      ? <p className="notice">Risk flags unavailable. An all-clear state is not assumed.</p>
      : flags.map(flag => <p key={flag.kind} className="notice">{flag.message}</p>)}
    {status === 'not_initialized' && <p className="muted">Paper ledger not initialized. Positions and orders are unavailable.</p>}
    {status === 'reconciliation_unavailable' && <p role="note">Paper account reconciliation unavailable or failed. Positions, orders, marks and risk limits are unavailable.</p>}
    {status === 'permission_denied' && <Denied />}
    {status !== 'available' && status !== 'not_initialized' && status !== 'reconciliation_unavailable' && status !== 'permission_denied' &&
      <p className="muted">Paper trading view unavailable. Positions are not shown.</p>}
    {status === 'available' && <>
      <h3>Open paper positions</h3>
      {book.positions_truncated === true && <p className="muted">Position list truncated. The count includes positions that are not shown.</p>}
      {positions === null && <p className="muted">Open paper positions unavailable.</p>}
      {positions?.map(row => <p key={row.symbol} className="muted">{row.symbol}: {row.quantity} units · average cost {row.average}</p>)}
      {positions?.length === 0 && <p className="muted">No open paper positions.</p>}
      <BookOrderList title="Open paper orders" orders={book.open_orders} reason={book.open_orders_reason}
        truncated={book.open_orders_truncated} empty="No open paper orders." />
      <BookOrderList title="Recent paper orders" orders={book.recent_orders} reason={book.recent_orders_reason}
        truncated={book.recent_orders_truncated} empty="No paper orders recorded." />
      {book.recent_orders_order === 'client_order_id' && Array.isArray(book.recent_orders) && book.recent_orders.length > 0 &&
        <p className="muted">Recorded orders are ordered by client order id, not by time.</p>}
    </>}
  </>;
}

export function AdminCentre({ apiBase = '/api' }: { apiBase?: string }) {
  const [tokenInput, setTokenInput] = useState('');
  const [token, setToken] = useState<string | null>(null);
  const [sections, setSections] = useState<Record<SectionKey, Section>>(() => ({
    overview: { status: 'idle' }, monitoring: { status: 'idle' }, operations: { status: 'idle' }, network: { status: 'idle' },
    feeds: { status: 'idle' }, paper: { status: 'idle' }, trading: { status: 'idle' }, risk: { status: 'idle' }, alerts: { status: 'idle' }, audit: { status: 'idle' },
  }));
  const [view, setView] = useState<SectionKey>('overview');
  const [gateNotice, setGateNotice] = useState('');
  const [loadedAt, setLoadedAt] = useState<number | null>(null);
  const [now, setNow] = useState(Date.now());
  const requestId = useRef(0);
  const pending = useRef<AbortController | null>(null);

  useEffect(() => {
    const stopClock = pollWhenVisible(() => setNow(Date.now()), 1000);
    return () => { stopClock(); pending.current?.abort(); };
  }, []);

  const load = useCallback(async (bearer: string) => {
    const id = ++requestId.current;
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setLoadedAt(null);
    setSections(prev => {
      const next = { ...prev };
      (Object.keys(next) as SectionKey[]).forEach(key => { next[key] = { status: 'loading' }; });
      return next;
    });
    const entries = await Promise.all(
      (Object.entries(SECTION_PATHS) as [SectionKey, string][]).map(
        async ([key, path]) => [key, await fetchSection(apiBase, path, bearer, controller.signal)] as const,
      ),
    );
    if (id !== requestId.current) return;
    setSections(Object.fromEntries(entries) as Record<SectionKey, Section>);
    setLoadedAt(Date.now());
    setNow(Date.now());
  }, [apiBase]);

  const connect = (event: React.FormEvent) => {
    event.preventDefault();
    const next = tokenInput.trim();
    if (!next) {
      setGateNotice('Enter an admin bearer token. It stays in memory for this page only.');
      return;
    }
    // Same credential bounds as the dashboard header builder: one
    // printable, bounded token. Anything else can never be a valid
    // Authorization header and must not be sent or scrubbed against.
    if (next.length > 4096 || !/^[\x21-\x7e]+$/.test(next)) {
      setGateNotice('That token is not a valid bearer token. Check it and try again.');
      return;
    }
    setGateNotice('');
    setToken(next);
    setTokenInput('');
    void load(next);
  };
  const disconnect = () => {
    requestId.current += 1;
    pending.current?.abort();
    setLoadedAt(null);
    setToken(null);
    setSections({
      overview: { status: 'idle' }, monitoring: { status: 'idle' }, operations: { status: 'idle' }, network: { status: 'idle' },
      feeds: { status: 'idle' }, paper: { status: 'idle' }, trading: { status: 'idle' }, risk: { status: 'idle' }, alerts: { status: 'idle' }, audit: { status: 'idle' },
    });
  };

  const overview = sections.overview.data;
  const monitoring = sections.monitoring.data;
  const operations = sections.operations.data;
  const network = sections.network.data;
  const feeds = sections.feeds.data;
  const paper = sections.paper.data;
  const trading = sections.trading.data;
  const risk = sections.risk.data;
  const alerts = sections.alerts.data;
  const audit = auditEntries(sections.audit.data);
  const adapters = objectRows(feeds?.adapters);
  const flags = objectRows(risk?.flags);
  const activeAlerts = objectRows(alerts?.active);
  const acknowledgedAlerts = objectRows(alerts?.acknowledged);
  const positions = objectRows(paper?.positions);
  const outbox = (network?.outbox as JsonObject | undefined);
  const peerHealth = network?.peer_health as JsonObject | undefined;
  const localLiveNode = network?.local_live_node as JsonObject | undefined;
  const localPeerMetrics = network?.local_peer_metrics as JsonObject | undefined;
  const peerRows = localPeerRows(localPeerMetrics);
  const enrolledNodes = peerNodes(peerHealth);
  const role = typeof overview?.role === 'string' ? overview.role : null;

  const renderSection = (key: SectionKey, content: React.ReactNode) => {
    const section = sections[key];
    if (section.status === 'loading') return <p>Loading…</p>;
    if (section.status === 'idle') return <p>Not loaded.</p>;
    if (section.status === 'denied') return <Denied />;
    if (section.status === 'error') {
      return <SectionError detail={String(section.data?.detail || '')} />;
    }
    return <>{content}</>;
  };

  if (!token) {
    return <div className="shell"><a className="skip-link" href="#admin-main">Skip to main content</a><main className="main" id="admin-main" tabIndex={-1} style={{ maxWidth: 720 }}>
      <div className="top"><div>
        <div className="eyebrow">OSIRIS EYE / Admin</div>
        <h1>Control Centre</h1>
        <p>Authenticated read-only operations dashboard</p>
      </div><div className="pill">◉ Awaiting authenticated API</div></div>
      <section className="panel" aria-label="Admin authentication">
        <h3>Operator authentication</h3>
        <form onSubmit={connect}>
          <label htmlFor="admin-token">Admin bearer token</label>
          <input id="admin-token" type="password" autoComplete="off"
            value={tokenInput} onChange={event => setTokenInput(event.target.value)}
            style={{ display: 'block', width: '100%', margin: '10px 0', padding: 10 }} />
          <button className="button" type="submit">Connect</button>
        </form>
        {gateNotice && <p role="alert">{gateNotice}</p>}
        <p className="notice">The token is held in memory only and is never stored, logged or displayed.
          Authorization is enforced by the API for every request.</p>
        <p className="muted">Research and paper operations only — no live trading. No fabricated metrics:
          sections show exactly what the authenticated API returns.</p>
      </section>
    </main></div>;
  }

  return <div className="shell">
    <a className="skip-link" href="#admin-main">Skip to main content</a>
    <aside className="side">
      <div className="logo">◉ OSIRIS <span>EYE</span></div>
      <div className="sub">CONTROL CENTRE</div>
      <nav aria-label="Admin sections">
        {(Object.keys(SECTION_PATHS) as SectionKey[]).map(key => (
          <button type="button" key={key} aria-current={view === key ? 'page' : undefined}
            onClick={() => setView(key)}>{key}</button>
        ))}
      </nav>
      <p className="muted">Role: <span className="status">{role || '…'}</span></p>
      <button type="button" className="button" onClick={() => void load(token)}>Refresh</button>
      <button type="button" className="button" onClick={disconnect} style={{ marginTop: 8 }}>Disconnect</button>
    </aside>
    <main className="main" id="admin-main" tabIndex={-1}>
      <div className="top"><div>
        <div className="eyebrow">Authenticated / read-only / paper</div>
        <h1>{view}</h1>
      </div><div className="pill">◉ No live trading</div></div>
      {loadedAt !== null && (now - loadedAt > 60_000
        ? <p role="alert" className="notice">Snapshot loaded at {new Date(loadedAt).toISOString()} is stale.
            Balances, health and alerts below may have changed; Refresh before acting on them.</p>
        : <p className="muted">Snapshot loaded at {new Date(loadedAt).toISOString()}. Refresh for current state.</p>)}

      {view === 'overview' && <section className="panel" aria-label="Overview">
        {renderSection('overview', <div className="settings">
          <div className="setting"><span>Ingestion kill switch</span><span>{boolText(overview?.ingestion_enabled)}</span></div>
          <div className="setting"><span>Feed adapters (suspended)</span><span>
            {countText((overview?.feeds as JsonObject | undefined)?.adapter_count)} ({countText((overview?.feeds as JsonObject | undefined)?.suspended_count)})
          </span></div>
          <div className="setting"><span>Stale quality reviews</span><span>{countText((overview?.feeds as JsonObject | undefined)?.stale_review_count)}</span></div>
          <div className="setting"><span>Paper ledger initialized</span><span>{boolText(overview?.paper_initialized)}</span></div>
          <div className="setting"><span>Active alerts</span><span>{countText(overview?.active_alert_count)}</span></div>
          <div className="setting"><span>Risk flags</span><span>{countText(overview?.risk_flag_count)}</span></div>
          <div className="setting"><span>Live trading authorized</span><span>{overview?.live_trading_authorized === false ? 'false' : 'Unavailable'}</span></div>
          <div className="setting"><span>Peer health</span><span>{overview?.peer_health === 'enrolled_registry' ? 'Enrolled registry' : 'unavailable'}</span></div>
          <div className="setting"><span>Enrolled peers</span><span>{overview?.peer_health === 'enrolled_registry' ? countText(overview?.enrolled_peer_count) : 'Unavailable'}</span></div>
          <div className="setting"><span>Outbox pending</span><span>{countText(overview?.outbox_pending)}</span></div>
        </div>)}
      </section>}

      {view === 'monitoring' && <section className="panel" aria-label="Monitoring">
        {renderSection('monitoring', <>
          <h3>Peer health</h3>
          <PeerHealthSummary health={monitoring?.peer_health as JsonObject | undefined} />
          <h3>Node status</h3>
          <NodeStatusPanel node={monitoring?.node_status as JsonObject | undefined} />
          <h3>Paper operations</h3>
          <PaperOperations paper={
            monitoring?.paper && typeof monitoring.paper === 'object'
              ? monitoring.paper as JsonObject
              : null
          } />
          <p className="notice">Read-only monitoring. This panel does not place orders, acknowledge alerts, or change node configuration.</p>
        </>)}
      </section>}

      {view === 'operations' && <section className="panel" aria-label="Operations">
        {renderSection('operations', <>
          <OperationsNodes nodes={operations?.nodes as JsonObject | undefined} />
          <h3>Paper trading</h3>
          <PaperTradingOperations paper={
            operations?.paper_trading && typeof operations.paper_trading === 'object'
              ? operations.paper_trading as JsonObject
              : null
          } />
          <p className="notice">Read-only paper operations. This view does not place orders, change ingestion, or change the paper halt.</p>
        </>)}
      </section>}

      {view === 'network' && <section className="panel" aria-label="Network">
        {renderSection('network', <>
          {peerHealth?.status === 'enrolled_registry' ? <>
            <p className="muted">Enrolled identities from the local registry. This is not a live session or health probe.</p>
            <div className="settings">
              <div className="setting"><span>Enrolled nodes</span><span>{registryCount(peerHealth, 'peer_count')}</span></div>
              <div className="setting"><span>Trusted</span><span>{registryCount(peerHealth, 'trusted_count')}</span></div>
              <div className="setting"><span>Public untrusted</span><span>{registryCount(peerHealth, 'public_untrusted_count')}</span></div>
            </div>
            {peerHealth.nodes_truncated === true && <p className="muted">Node list truncated. The enrolled count includes nodes that are not shown.</p>}
            {enrolledNodes?.map(node => <p key={node.id} className="muted">{node.trust} · {node.id} · enrolled {node.enrolled}</p>)}
            {enrolledNodes?.length === 0 && <p className="muted">No enrolled nodes.</p>}
            {enrolledNodes === null && <p className="muted">Node list unavailable.</p>}
          </> : <p className="muted">{peerUnavailableCopy(peerHealth)}</p>}
          <h3>Live local P2P node</h3>
          {localLiveNode?.status === 'observed' ? <>
            <p className="muted">Fresh loopback /health response from one configured node. Not a network-wide peer count or an authenticated health attestation.</p>
            <div className="settings">
              <div className="setting"><span>Ready</span><span>{boolText(localLiveNode.ready)}</span></div>
              <div className="setting"><span>Connected peers (local node)</span><span>{countText(localLiveNode.connected_peers)}</span></div>
              <div className="setting"><span>Bootstrap peers connected</span><span>{countText(localLiveNode.bootstrap_peers_connected)}</span></div>
              <div className="setting"><span>Relay reservations</span><span>{countText(localLiveNode.relay_reservations)}</span></div>
              <div className="setting"><span>Uptime seconds</span><span>{countText(localLiveNode.uptime_seconds)}</span></div>
            </div>
          </> : <p className="muted">Local node health unavailable. Configure a loopback port to enable; no live peer count is assumed.</p>}
          <h3>Local per-peer metrics</h3>
          {peerRows ? <>
            <p className="muted">Counters from this process&apos;s admitted connections and cryptographically verified delivery receipts. Receipt latency is admission acknowledgement, not a ping. This is one local node, not an independent-host measurement.</p>
            <div className="settings">
              <div className="setting"><span>Admitted peers</span><span>{countText(localPeerMetrics?.peer_count)}</span></div>
            </div>
            {peerRows.length === 0 && <p className="muted">The local node reported no admitted peers.</p>}
            {peerRows.map(peer => <div className="settings" key={peer.id}>
              <div className="setting"><span>Peer</span><span>{peer.id}</span></div>
              <div className="setting"><span>Connected</span><span>{String(peer.connected)}</span></div>
              <div className="setting"><span>Connections</span><span>{countText(peer.connections)}</span></div>
              <div className="setting"><span>Disconnects</span><span>{countText(peer.disconnects)}</span></div>
              <div className="setting"><span>Published messages</span><span>{countText(peer.published_messages)}</span></div>
              <div className="setting"><span>Verified receipts</span><span>{countText(peer.cryptographically_verified_receipts)}</span></div>
              <div className="setting"><span>Unconfirmed timeouts</span><span>{countText(peer.unconfirmed_timeouts)}</span></div>
              <div className="setting"><span>Latest receipt latency ms</span><span>{peer.latestLatencyMs == null ? 'none' : countText(peer.latestLatencyMs)}</span></div>
              <div className="setting"><span>Latency samples</span><span>{countText(peer.samples)}</span></div>
            </div>)}
          </> : <p className="muted">{localPeerMetrics?.status === 'observed'
            ? 'Per-peer metrics failed local validation. No delivery or latency counts are shown.'
            : peerMetricsUnavailableCopy(localPeerMetrics)}</p>}
          <div className="settings">
            <div className="setting"><span>Ingestion enabled</span><span>{boolText(network?.ingestion_enabled)}</span></div>
            <div className="setting"><span>Outbox configured</span><span>{boolText(outbox?.configured)}</span></div>
            <div className="setting"><span>Outbox pending</span><span>{countOrUnavailable(outbox, 'pending')}</span></div>
            <div className="setting"><span>Outbox rejected</span><span>{countOrUnavailable(outbox, 'rejected')}</span></div>
            <div className="setting"><span>Outbox delivered</span><span>{countOrUnavailable(outbox, 'delivered')}</span></div>
            <div className="setting"><span>Peer telemetry</span><span>{peerTelemetryLabel(network?.peer_telemetry)}</span></div>
          </div>
          {outbox?.delivered_meaning === 'local_node_process_not_remote_receipt' && <p className="muted">Delivered counts are local node handoff, not remote peer receipts.</p>}
          <h3>Rejection reasons</h3>
          {rejectionReasons(outbox)?.map(reason => <p key={reason.reason} className="muted">{reason.reason}: {reason.count}</p>)}
          {rejectionReasons(outbox)?.length === 0 && <p className="muted">No rejected messages.</p>}
          {rejectionReasons(outbox) === null && <p className="muted">Rejection reasons unavailable.</p>}
        </>)}
      </section>}

      {view === 'feeds' && <section className="panel" aria-label="Feeds">
        {renderSection('feeds', <>
          {adapters === null && <p className="muted">Adapters unavailable.</p>}
          {adapters?.map((adapter, index) => {
            const review = adapter.quality_review && typeof adapter.quality_review === 'object'
              ? adapter.quality_review as JsonObject : undefined;
            const name = textOrUnavailable(adapter.adapter, 128);
            const instruments = Array.isArray(adapter.instruments)
              ? adapter.instruments.filter(item => typeof item === 'string').join(', ')
              : 'Unavailable';
            const freshness = review?.fresh === true ? 'fresh' : review?.fresh === false ? 'stale' : 'unavailable';
            return <div className="setting" key={`${name}-${index}`}>
              <span>{name} · {instruments} · review {textOrUnavailable(review?.status, 64)} ({freshness}){adapter.suspended === true ? ' · SUSPENDED' : adapter.suspended === false ? '' : ' · suspension state unavailable'}</span>
            </div>;
          })}
          {adapters?.length === 0 && <p className="muted">No adapters registered.</p>}
        </>)}
      </section>}

      {view === 'paper' && <section className="panel" aria-label="Paper trading">
        {renderSection('paper', paper?.source_ledger === 'canonical_execution' &&
          (paper?.reconciliation as JsonObject | undefined)?.passed !== true
          ? <p role="note">Paper account reconciliation unavailable or failed. Balances, positions and P&amp;L are unavailable.</p>
          : paper?.initialized === true ? <>
          <p className="muted">{paper?.source_ledger === 'canonical_execution'
            ? 'Paper execution account · reconciled orders, fills and balances.'
            : 'Legacy synthetic account · open orders are not stored.'}</p>
          <div className="settings">
            <div className="setting"><span>Mode</span><span>{PAPER_MODES[String(paper?.mode)] ?? 'Unavailable'}</span></div>
            <div className="setting"><span>Cash</span><span>{balanceText(paper?.cash)}</span></div>
            <div className="setting"><span>Paper fills</span><span>{countText(paper?.fill_count)}</span></div>
            <div className="setting"><span>Open orders</span><span>{Array.isArray(paper?.open_orders) ? paper.open_orders.length : 'Unavailable'}</span></div>
            <div className="setting"><span>Cost basis</span><span>{paper?.cost_basis_gross == null ? 'Unavailable' : moneyText(paper.cost_basis_gross)}</span></div>
            <div className="setting"><span>Market value</span><span>{paper?.marks_available !== true || paper?.market_value == null ? 'Unavailable without marks' : moneyText(paper.market_value)}</span></div>
            <div className="setting"><span>Realized P&amp;L</span><span>{moneyText((paper?.pnl as JsonObject | undefined)?.realized)}</span></div>
            <div className="setting"><span>Unrealized P&amp;L</span><span>{paper?.marks_available !== true || (paper?.pnl as JsonObject | undefined)?.unrealized == null ? 'Unavailable without marks' : moneyText((paper?.pnl as JsonObject).unrealized)}</span></div>
            <div className="setting"><span>Equity</span><span>{paper?.marks_available !== true || (paper?.pnl as JsonObject | undefined)?.equity == null ? 'Unavailable without marks' : moneyText((paper?.pnl as JsonObject).equity)}</span></div>
            <div className="setting"><span>Live trading authorized</span><span>{paper?.live_trading_authorized === false ? 'false' : 'Unavailable'}</span></div>
          </div>
          {positions === null && <p className="muted">Positions unavailable.</p>}
          {positions?.map((position, index) => <p key={index} className="muted">
            {textOrUnavailable(position.symbol, 64)}: {moneyText(position.quantity)} units · average cost {moneyText(position.average_cost)}
          </p>)}
          {positions?.length === 0 && <p className="muted">No open paper positions.</p>}
          <h3>Recent paper fills</h3>
          {fillRows(paper)?.map(fill => <p key={`${fill.side}-${fill.symbol}-${fill.quantity}-${fill.price}`} className="muted">
            {fill.side} {fill.symbol} {fill.quantity} @ {fill.price}
          </p>)}
          {fillRows(paper)?.length === 0 && <p className="muted">No paper fills recorded.</p>}
          {fillRows(paper) === null && <p className="muted">Recent fills unavailable.</p>}
        </> : <p className="muted">Paper ledger not initialized · cash, positions and P&amp;L unavailable</p>)}
      </section>}

      {view === 'trading' && <section className="panel" aria-label="Paper trading book">
        {renderSection('trading', <PaperTradingBook book={trading} />)}
      </section>}

      {view === 'risk' && <section className="panel" aria-label="Risk">
        {renderSection('risk', <>
          <div className="settings">
            <div className="setting"><span>Risk gate</span><span>{risk?.risk_gate === 'enforced' ? 'enforced' : 'Unavailable'}</span></div>
            <div className="setting"><span>Exposure</span><span>{risk?.exposure === 'unavailable_without_marks' ? 'Unavailable without marks' : moneyText(risk?.exposure)}</span></div>
            <div className="setting"><span>Cost basis</span><span>{risk?.cost_basis_gross == null ? 'Unavailable' : moneyText(risk.cost_basis_gross)}</span></div>
          </div>
          {flags === null && <p className="muted">Risk flags unavailable.</p>}
          {flags?.map((flag, index) => <p key={index} className="notice">
            [{textOrUnavailable(flag.severity, 32)}] {textOrUnavailable(flag.message, 500)}
          </p>)}
          {flags?.length === 0 && <p className="status">No active risk flags.</p>}
        </>)}
      </section>}

      {view === 'alerts' && <section className="panel" aria-label="Alerts">
        {renderSection('alerts', <>
          <p className="muted">Storage: {alerts?.storage === 'sqlite' && alerts?.durable === true
            ? 'local alert database'
            : alerts?.storage === 'process_memory_not_durable' && alerts?.durable === false
              ? 'process memory, not durable' : 'unavailable'}. This view cannot acknowledge alerts.</p>
          <p className="muted">{alerts?.storage === 'sqlite' && alerts?.durable === true
            ? (alerts?.initialized === false
              ? 'No alert has been stored yet. Raised alerts are kept in the local database across restarts.'
              : 'Raised alerts are kept in the local database across restarts. This is not a compliance archive.')
            : alerts?.storage === 'process_memory_not_durable' && alerts?.durable === false
              ? 'Alerts are lost on restart. They are not a durable audit log.'
              : 'Alert durability unavailable.'}</p>
          <p className="muted">Active count: {countText(alerts?.active_count)} · Acknowledged count: {countText(alerts?.acknowledged_count)}</p>
          {activeAlerts === null && <p className="muted">Active alerts unavailable.</p>}
          {activeAlerts?.map((alert, index) => <div className="setting" key={index}>
            <span>[{textOrUnavailable(alert.severity, 32)}] {textOrUnavailable(alert.message, 500)} · {timeText(alert.raised_at)}</span>
          </div>)}
          {activeAlerts?.length === 0 && <p className="status">No active alerts.</p>}
          {acknowledgedAlerts === null && <p className="muted">Acknowledged alerts unavailable.</p>}
          {acknowledgedAlerts?.map((alert, index) => <p key={index} className="muted">
            Acknowledged: {textOrUnavailable(alert.alert_id, 128)} by {textOrUnavailable(alert.acknowledged_by, 64)}
          </p>)}
          {acknowledgedAlerts?.length === 0 && <p className="muted">No acknowledged alerts.</p>}
        </>)}
      </section>}

      {view === 'audit' && <section className="panel" aria-label="Audit log">
        {renderSection('audit', audit === null
          ? <p className="muted">Audit log unavailable. No entries are assumed.</p>
          : <>
            <p className="muted">Admin decisions from process memory (bounded to the latest 100 shown of 1000 kept).
              This is not a durable compliance archive; entries are lost on restart and cannot be erased through this view.</p>
            {audit.length === 0 && <p className="muted">No audit entries recorded in this process.</p>}
            {audit.map((entry, index) => <div className="setting" key={index}>
              <span>{entry.recordedAt} · {entry.role} · {entry.action} · {entry.decision}
                {entry.detail ? ` · ${entry.detail}` : ''}</span>
            </div>)}
          </>)}
      </section>}

      <p className="notice">Read-only paper dashboard. It does not place orders or change ingestion, feeds, or alerts.
        Live trading is not authorized.</p>
    </main>
  </div>;
}

export default AdminCentre;
