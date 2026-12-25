import { useEffect, useRef, useState } from 'react';
import { amount, balanceAmount, Bars, count, Dashboard, object, Provider, readApi, parseBars, parseDashboard, parseSignalProvenance, QUICKSTART_AUTO_CONNECT, rows, textValue, useDashboard, type Row } from './dashboardData';
import { MAX_BARS_JSON_BYTES, MAX_JSON_BYTES } from './boundedJson';
import LiveCryptoTape from './LiveCryptoTape';
import { SourceViews } from './SourceViews';
import { IntelligencePanel } from './IntelligencePanel';
import { SystemsStatusPanel } from './SystemsStatusPanel';
import { PaperPipelinePanel } from './PaperPipelinePanel';
import { ControlPlaneStatusPanel, ExperimentsPanel, IncidentsPanel, JobsPanel, KeylessFreshnessPanel } from './OpsPanels';
import { ApiHealthPanel, AttributionPanel, CommandCentrePanel, DedicatedSystemsPanel, DurableStoragePanel, ExecutionTcaPanel, MetricsPanel, RecordLookupPanel } from './RoutePanels';
import { RbacDeniedPanel, RbacGroupPanel } from './RbacRoutePanels';
import './dashboardWorkspace.css';

function Panel({ title, children }: { title: string; children: React.ReactNode }) {
  return <section className="panel dashboard-panel" aria-label={title}>
    <div className="panel-head"><h2>{title}</h2></div>{children}
  </section>;
}
// Dashboard lists come from a multi-MiB snapshot body: rendering every
// row can stall the tab, and rows() silently dropping a malformed row
// can fabricate a partial/empty book. Strict lists render at most 100
// rows with an explicit showing-note; any malformed row makes that
// list unavailable instead of partial.
const MAX_RENDERED_ROWS = 100;
function strictRows(value: unknown): Row[] | null {
  if (!Array.isArray(value)) return null;
  const parsed = rows(value);
  return parsed.length === value.length ? parsed : null;
}
function Metrics({ values }: { values: [string, string][] }) {
  return <dl className="dashboard-metrics">{values.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>;
}
function PaperAccount({ data }: { data: Dashboard }) {
  const paper = data.paper;
  const verified = paper?.source_ledger === 'canonical_execution' && paper.initialized === true && object(paper.reconciliation)?.passed === true;
  const pnl = verified ? object(paper.pnl) : null;
  const positions = strictRows(paper?.positions);
  const fills = strictRows(paper?.recent_fills);
  return <Panel title="Canonical paper account">
    {data.research_access === 'denied' ? <p>Access denied for this role.</p> : !verified ?
      <p role="status">Verified paper accounting unavailable. Configure a canonical account and resolve reconciliation before balances can be shown.</p> : <>
      <Metrics values={[
        ['Paper cash', balanceAmount(paper.cash)], ['Realized P&L', amount(pnl?.realized)],
        ['Unrealized P&L', paper.marks_available === true ? amount(pnl?.unrealized) : 'Unavailable'],
        ['Equity', paper.marks_available === true ? amount(pnl?.equity) : 'Unavailable'],
        ['Market value', paper.marks_available === true ? amount(paper.market_value) : 'Unavailable'], ['Paper fills', count(paper.fill_count)],
      ]}/>
      <p>Ledger reconciliation: PASS · {paper.kill_switch_active === true ? 'Paper execution halted' : paper.kill_switch_active === false ? 'Paper account only' : 'Paper halt state unavailable'}</p>
      {paper.marks_available !== true && <p>Fresh marks unavailable. Unrealized P&amp;L and equity are withheld.</p>}
      {typeof paper.valuation_as_of === 'string' && <p>Valuation as of: {textValue(paper.valuation_as_of)}</p>}
      {/* A missing/malformed positions list is unavailable, never an
          empty book: only a real empty array may say "no positions". */}
      {positions ? <>
        <p>Open paper positions: {count(positions.length)}</p>
        <div className="dashboard-table"><table><caption>Canonical positions</caption><thead><tr><th scope="col">Symbol</th><th scope="col">Quantity</th><th scope="col">Average cost</th></tr></thead>
          <tbody>{positions.slice(0, MAX_RENDERED_ROWS).map((position, i) => <tr key={i}><td>{textValue(position.symbol)}</td><td>{amount(position.quantity)}</td><td>{amount(position.average_cost)}</td></tr>)}</tbody></table></div>
        {positions.length > MAX_RENDERED_ROWS && <p role="status">Showing the first {MAX_RENDERED_ROWS} of {positions.length} paper positions.</p>}
        {positions.length === 0 && <p>No paper positions recorded.</p>}
      </> : <p role="status">Paper positions unavailable in this snapshot. An empty book is not assumed.</p>}
      {fills ? <><div className="dashboard-table"><table><caption>Recent paper fills</caption><thead><tr><th scope="col">Symbol</th><th scope="col">Side</th><th scope="col">Quantity</th><th scope="col">Price</th></tr></thead>
        <tbody>{fills.slice(0, MAX_RENDERED_ROWS).map((fill, i) => <tr key={i}><td>{textValue(fill.symbol)}</td><td>{textValue(fill.side)}</td><td>{amount(fill.quantity)}</td><td>{amount(fill.price)}</td></tr>)}</tbody></table></div>
        {fills.length > MAX_RENDERED_ROWS && <p role="status">Showing the first {MAX_RENDERED_ROWS} of {fills.length} recent paper fills.</p>}</>
        : <p>Recent paper fills unavailable in this snapshot.</p>}
    </>}
    <p className="muted">Simulated ledger values. No broker account or real money is represented.</p>
  </Panel>;
}
function Portfolio({ data }: { data: Dashboard }) {
  const portfolio = object(data.portfolio);
  const symbolRows = strictRows(portfolio?.symbols);
  const symbols = symbolRows ?? [];
  const totals = [portfolio?.realized_pnl, portfolio?.fees, portfolio?.unrealized_pnl, portfolio?.price_movement];
  const ready = portfolio?.state === 'ready' && portfolio.reconciled_to_account === true && portfolio.live_execution === false
    && portfolio.strategy_attributed === false && portfolio.slippage_attributed === false && portfolio.source === 'paper_book'
    && totals.every(value => amount(value) !== 'Unavailable')
    && symbolRows !== null && symbols.length <= 1000
    && new Set(symbols.map(row => row.symbol)).size === symbols.length
    && symbols.every(row => typeof row.symbol === 'string' && row.symbol.trim() && row.symbol.length <= 200
      && [row.realized_pnl, row.fees, row.unrealized_pnl, row.price_movement].every(value => amount(value) !== 'Unavailable'));
  return <Panel title="Paper portfolio attribution">
    {data.research_access === 'denied' ? <p>Access denied for this role.</p> : !ready ?
      <p role="status">Portfolio attribution unavailable. Symbol P&amp;L is withheld until the paper book reconciles. No zero is substituted.</p> : <>
      <p>Source: paper book · as of {textValue(portfolio?.as_of)} · Strategy tags: not applied · Slippage: not attributed</p>
      <Metrics values={[
        ['Realized P&L', amount(portfolio?.realized_pnl)], ['Fees', amount(portfolio?.fees)],
        ['Unrealized P&L', amount(portfolio?.unrealized_pnl)], ['Price movement', amount(portfolio?.price_movement)],
      ]}/>
      <div className="dashboard-table"><table><caption>Symbol price movement</caption><thead><tr><th scope="col">Symbol</th><th scope="col">Realized</th><th scope="col">Fees</th><th scope="col">Unrealized</th><th scope="col">Price movement</th></tr></thead>
        <tbody>{symbols.slice(0, MAX_RENDERED_ROWS).map(row => <tr key={textValue(row.symbol)}><td>{textValue(row.symbol)}</td><td>{amount(row.realized_pnl)}</td><td>{amount(row.fees)}</td><td>{amount(row.unrealized_pnl)}</td><td>{amount(row.price_movement)}</td></tr>)}</tbody></table></div>
      {symbols.length > MAX_RENDERED_ROWS && <p role="status">Showing the first {MAX_RENDERED_ROWS} of {symbols.length} symbols.</p>}
      {symbols.length === 0 && <p>No symbol P&amp;L recorded on the reconciled paper book.</p>}
    </>}
    <p className="muted">Paper book only. This is not a broker portfolio, and it cannot place an order.</p>
  </Panel>;
}
function Risk({ data }: { data: Dashboard }) {
  const flagRows = strictRows(data.risk?.flags);
  const flags = flagRows !== null && !(typeof data.risk?.flag_count === 'number'
    && Number.isSafeInteger(data.risk.flag_count) && data.risk.flag_count < flagRows.length)
    ? flagRows : null;
  const verified = data.paper?.source_ledger === 'canonical_execution' && data.paper.initialized === true && object(data.paper.reconciliation)?.passed === true;
  return <Panel title="Risk & alerts">
    {!data.risk ? <p>Access denied for this role.</p> : <>
      <Metrics values={[
        ['Risk flags', count(data.risk.flag_count)], ['Marked exposure', verified && data.paper?.marks_available === true ? amount(data.risk.market_value) : 'Unavailable'],
        ['Cost basis gross', verified ? amount(data.risk.cost_basis_gross) : 'Unavailable'], ['Risk gate', textValue(data.risk.risk_gate)],
      ]}/>
      {flags === null
        ? <p role="status">Risk flags unavailable in this snapshot. An all-clear is not assumed.</p>
        : <>
          {flags.slice(0, MAX_RENDERED_ROWS).map((flag, i) => <p key={i}><strong>{textValue(flag.severity)}:</strong> {textValue(flag.message)}</p>)}
          {flags.length > MAX_RENDERED_ROWS && <p role="status">Showing the first {MAX_RENDERED_ROWS} of {flags.length} risk flags.</p>}
          {typeof data.risk.flag_count === 'number' && Number.isSafeInteger(data.risk.flag_count)
            && data.risk.flag_count > flags.length
            && <p role="status">Showing {flags.length} of {data.risk.flag_count} reported risk flags.</p>}
          {flags.length === 0 && <p>No flags reported by this snapshot.</p>}
        </>}
      <p className="muted">Derived backend flags; independent risk approval and a live risk score are not available.</p>
    </>}
  </Panel>;
}
function Feeds({ data }: { data: Dashboard }) {
  const adapters = strictRows(data.feeds.adapters);
  return <Panel title="Feed quality & sources">
    <Metrics values={[
      ['Registered feed entitlements', count(data.feeds.adapter_count)],
      ['Suspended feeds', count(data.feeds.suspended_count)], ['Stale quality reviews', count(data.feeds.stale_review_count)],
    ]}/>
    {adapters === null
      ? <p role="status">Feed adapters unavailable in this snapshot. A registered-feed list is not assumed.</p>
      : <>
        {adapters.slice(0, MAX_RENDERED_ROWS).map((feed, i) => <p key={i}>{textValue(feed.adapter)} · {feed.suspended === true ? 'Suspended' : feed.suspended === false ? 'Registered' : 'Suspension state unavailable'} · quality review {object(feed.quality_review)?.fresh === true ? 'fresh' : 'stale or unavailable'}</p>)}
        {adapters.length > MAX_RENDERED_ROWS && <p role="status">Showing the first {MAX_RENDERED_ROWS} of {adapters.length} feed adapters.</p>}
      </>}
    <div className="dashboard-table"><table><caption>Configured market adapters</caption><thead><tr><th scope="col">Provider</th><th scope="col">Source mode</th><th scope="col">Asset classes</th><th scope="col">Request capability</th></tr></thead>
      <tbody>{data.providers.map(p => <tr key={p.provider}><td>{p.provider}</td><td>{p.mode}</td><td>{p.supported_asset_classes.join(', ')}</td><td>{p.available ? 'Configured' : 'Unavailable'}</td></tr>)}</tbody></table></div>
    <p className="muted">Adapter configuration does not verify upstream connectivity, real-time coverage or redistribution rights.</p>
  </Panel>;
}
function KeylessArchive({ data }: { data: Dashboard }) {
  const archive = object(data.keyless_archive);
  const series = rows(archive?.series);
  const usable = archive?.signals_allowed === true && archive.fresh === true && archive.chain_verified === true;
  return <Panel title="Keyless archive (local, unlicensed)">
    {data.research_access === 'denied' ? <p>Access denied for this role.</p> : !archive ?
      <p role="status">Keyless archive summary unavailable. Run a keyless ingest, then refresh; no data is invented.</p> : <>
      <Metrics values={[
        ['Archive records', count(archive.records)],
        ['Hash chain', archive.chain_verified === true ? 'Verified' : 'Not verified'],
        ['Freshness', textValue(archive.freshness_status)],
        ['Signals', usable ? 'Allowed (fresh keyless data)' : 'Withheld (stale, missing or unverified)'],
        ['Licensed', 'No (licensed=false)'],
        ['Peer relay', 'Not authorized'],
      ]}/>
      {archive.available !== true && <p>No keyless bars archived yet. Expected series are shown as missing, not as data.</p>}
      {archive.chain_verified !== true && <p role="alert">Archive chain is not verified. Its contents are withheld from signals.</p>}
      <div className="dashboard-table"><table><caption>Keyless archive series</caption><thead><tr><th scope="col">Provider</th><th scope="col">Symbol</th><th scope="col">Bars</th><th scope="col">Latest bar (UTC)</th><th scope="col">State</th><th scope="col">Usable close</th></tr></thead>
        <tbody>{series.map((row, i) => <tr key={i}><td>{textValue(row.provider)}</td><td>{textValue(row.symbol)}</td><td>{count(row.bars)}</td><td>{textValue(row.latest_event_time)}</td><td>{row.fresh === true ? 'Fresh' : 'Stale / missing'}</td><td>{usable && row.fresh === true && typeof row.usable_close === 'number' ? String(row.usable_close) : 'Withheld'}</td></tr>)}</tbody></table></div>
      {series.length === 0 && <p>No keyless series reported in this snapshot.</p>}
    </>}
    <p className="muted">Local research archive only (Coinbase/Kraken public candles). Not licensed, not redistributable, never relayed to peers, and never a live-trading authorization. Paper-only.</p>
  </Panel>;
}
function Network({ data }: { data: Dashboard }) {
  const node = object(data.network.local_live_node), peers = object(data.network.peer_health), outbox = object(data.network.outbox);
  const captured = data.peer_metrics?.captured_ms, report = object(data.peer_metrics?.report);
  const peerRows = strictRows(report?.peers);
  const recent = typeof captured === 'number' && Number.isSafeInteger(captured) &&
    captured <= Date.now() && Date.now() - captured <= 60_000 && report?.schema === 'osiris.peer-metrics.v1' &&
    report.scope === 'local-node-process' && report.latency_kind === 'verified_receipt_admission_ack' &&
    peerRows !== null && peerRows.length <= 1000 &&
    peerRows.every(peer => textValue(peer.peer_id) !== 'Unavailable') &&
    new Set(peerRows.map(peer => peer.peer_id)).size === peerRows.length;
  return <Panel title="Network telemetry">
    <Metrics values={[
      ['Local node', textValue(node?.status)], ['Telemetry source', textValue(data.network.peer_telemetry)],
      ['Enrolled peers', peers?.status === 'enrolled_registry' ? count(peers.peer_count) : 'Unavailable'],
      ['Local connected peers', node?.status === 'observed' ? count(node.connected_peers) : 'Unavailable'],
      ['Pending observations', outbox?.available === true ? count(outbox.pending) : 'Unavailable'],
      ['P2P ingestion', typeof data.network.ingestion_enabled === 'boolean' ? data.network.ingestion_enabled ? 'Enabled' : 'Disabled' : 'Unavailable'],
      ['Network status', data.network.schema === 'osiris.admin_network_status.v1' ? 'Backend projection' : 'Unavailable'],
      ['Live trading', data.network.live_trading_authorized === false ? 'Not authorized (paper-only)' : 'Unavailable'],
    ]}/>
    {recent ? <>
      <p>Local peer report captured: {new Date(captured).toISOString()}</p>
      <div className="dashboard-table"><table><caption>Recorded local peer metrics</caption><thead><tr><th scope="col">Peer</th><th scope="col">Connected at capture</th><th scope="col">Verified receipts</th><th scope="col">Timeouts</th><th scope="col">Disconnects</th></tr></thead>
        <tbody>{(peerRows ?? []).slice(0, MAX_RENDERED_ROWS).map((peer, i) => <tr key={i}><td>{textValue(peer.peer_id)}</td><td>{typeof peer.connected === 'boolean' ? peer.connected ? 'Yes' : 'No' : 'Unavailable'}</td><td>{count(peer.cryptographically_verified_receipts)}</td><td>{count(peer.unconfirmed_timeouts)}</td><td>{count(peer.disconnects)}</td></tr>)}</tbody></table></div>
      {(peerRows?.length ?? 0) > MAX_RENDERED_ROWS && <p role="status">Showing the first {MAX_RENDERED_ROWS} of {peerRows!.length} peers.</p>}
    </> : <p>Recent per-peer telemetry unavailable. Stored or uncollected metrics are not shown as current.</p>}
    <p className="muted">Enrollment is not a live peer count. Independent-host connectivity and acceptance remain unverified.</p>
  </Panel>;
}
function Signals({ data }: { data: Dashboard }) {
  const pipeline = data.pipeline, strategy = object(pipeline?.strategy), intent = object(pipeline?.intent);
  const recorded = !!pipeline?.instrument && pipeline.proposal !== 'none';
  const provenance = recorded ? parseSignalProvenance(pipeline) : null;
  return <Panel title="Recorded research signal">
    {!pipeline ? <p>Access denied for this role.</p> : !recorded ?
      <p>No recorded research signal available. Run an authorized paper research cycle before a signal can be shown.</p> : <>
      <Metrics values={[
        ['Instrument', textValue(pipeline.instrument)], ['Source', textValue(pipeline.source)],
        ['Decision time', textValue(pipeline.timestamp)], ['Feed state now', textValue(pipeline.feed)],
        ['Research proposal', textValue(pipeline.proposal)], ['Risk state now', textValue(pipeline.risk)],
        ['Paper order', textValue(pipeline.order)], ['Direction', textValue(strategy?.side ?? intent?.side)],
        ['Strategy', textValue(strategy?.id)], ['Signal type', textValue(strategy?.type)],
      ]}/>
      {provenance ? <>
        <p>Observation provenance: {provenance.source} · {provenance.sourceMode}</p>
        <p>Event time: {provenance.eventTime} · Observed: {provenance.observedAt}</p>
        <p>Freshness window (seconds): {provenance.maxAgeSeconds}</p>
        <p>Recorded candle close: {provenance.price} · Assumed paper fill: {provenance.executionPrice}</p>
        <p>Fill assumption: {provenance.fillAssumption}. Historical observation only; not a live quote.</p>
      </> : <p>Signal observation provenance unavailable. No price or forecast is substituted.</p>}
      <p>{textValue(pipeline.detail, 'Historical paper decision only.')}</p>
      {pipeline.feed !== 'valid' && <p className="amber">The recorded signal has no fresh feed. It cannot authorize a new order.</p>}
    </>}
    <p className="muted">Validated AI score unavailable. No model confidence, probability, or expected return is calculated or shown.</p>
  </Panel>;
}

function MarketBars({ authorization, providers, diagnostic = false, oos = false, defaultProvider = 'coinbase-public' }: { authorization: string; providers: Provider[]; diagnostic?: boolean; oos?: boolean; defaultProvider?: string }) {
  const [provider, setProvider] = useState(defaultProvider);
  const [symbol, setSymbol] = useState(defaultProvider === 'stooq-daily' ? 'AAPL.US' : defaultProvider === 'frankfurter-ecb' ? 'EUR-USD' : defaultProvider === 'okx-public' ? 'BTC-USDT' : ['binance-public', 'bybit-public'].includes(defaultProvider) ? 'BTCUSDT' : 'BTC-USD');
  const [assetClass, setAssetClass] = useState(defaultProvider === 'stooq-daily' ? 'equity' : defaultProvider === 'frankfurter-ecb' ? 'fx' : 'crypto');
  const [windowHours, setWindowHours] = useState(['stooq-daily', 'frankfurter-ecb'].includes(defaultProvider) ? '720' : '1');
  const [data, setData] = useState<Bars | null>(null);
  const [regime, setRegime] = useState<Record<string, unknown> | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const generation = useRef(0), active = useRef<AbortController | null>(null);
  const selected = providers.find(p => p.provider === provider);
  useEffect(() => {
    generation.current += 1; active.current?.abort(); setData(null); setRegime(null); setError(''); setLoading(false);
    return () => { generation.current += 1; active.current?.abort(); };
  }, [authorization, provider, symbol, windowHours, assetClass, diagnostic, oos]);
  async function load() {
    if (!selected?.available) return;
    const current = ++generation.current;
    active.current?.abort();
    const controller = new AbortController(); active.current = controller;
    setData(null); setRegime(null); setError(''); setLoading(true);
    const timeout = setTimeout(() => controller.abort(), 12_000);
    const end = new Date().toISOString(), start = new Date(Date.now() - Number(windowHours) * 3600_000).toISOString();
    const requested = symbol.trim().toUpperCase();
    const params = new URLSearchParams({ provider, symbol: requested, start, end, asset_class: assetClass });
    try {
      const result = await readApi(`/market/${oos ? 'regime/oos' : diagnostic ? 'regime' : 'bars'}?${params}`, authorization, controller.signal, oos || diagnostic ? MAX_JSON_BYTES : MAX_BARS_JSON_BYTES);
      if (oos) {
        const report = object(result);
        const overall = object(report?.overall);
        const byRegime = object(report?.by_regime);
        const bucket = (value: unknown) => {
          const row = object(value);
          return !!row && typeof row.observations === 'number' && Number.isSafeInteger(row.observations) && row.observations >= 0 &&
            (row.mean_next_log_return === null || (typeof row.mean_next_log_return === 'number' && Number.isFinite(row.mean_next_log_return)));
        };
        if (!report || report.schema !== 'osiris.regime-oos.v1' || report.provider !== provider || report.symbol !== requested ||
            report.live_execution !== false || report.predictive_model_approved !== false ||
            report.independent_model_approval !== false || report.statistical_significance_tested !== false ||
            report.independent_observations !== false || report.thresholds_fitted_on_history !== false ||
            report.causal_feature_availability_enforced !== true ||
            typeof report.evaluated_observations !== 'number' || !Number.isSafeInteger(report.evaluated_observations) ||
            report.evaluated_observations < 1 || !bucket(overall) || !byRegime ||
            !['trending', 'ranging', 'stressed'].every(key => bucket(byRegime[key]))) throw new Error('Invalid regime out-of-sample report.');
        if (current === generation.current && !controller.signal.aborted) setRegime(report);
      } else if (diagnostic) {
        const report = object(result);
        if (!report || report.schema !== 'osiris.regime-diagnostic.v1' || report.provider !== provider || report.symbol !== requested ||
            report.live_execution !== false || report.independent_model_approval !== false ||
            !['ranging', 'trending_up', 'trending_down', 'volatile', 'crisis'].includes(String(report.label)) ||
            ![report.per_observation_volatility, report.directional_efficiency, report.max_drawdown].every(value => typeof value === 'number' && Number.isFinite(value))) throw new Error('Invalid regime diagnostic.');
        if (current === generation.current && !controller.signal.aborted) setRegime(report);
      } else {
        const bars = parseBars(result, provider, requested, start, end);
        if (current === generation.current && !controller.signal.aborted) setData(bars);
      }
    } catch (failure) {
      if (current === generation.current) setError(controller.signal.aborted ? 'Market request timed out.' : failure instanceof Error ? failure.message : 'Market data unavailable.');
    } finally { clearTimeout(timeout); if (current === generation.current) setLoading(false); }
  }
  const bars = data?.bars.slice(-300) ?? [];
  const low = Math.min(...bars.map(b => b.low)), high = Math.max(...bars.map(b => b.high));
  const span = high - low || 1;
  const first = bars[0], last = bars.at(-1);
  const points = bars.map(b => `${20 + 660 * (Date.parse(b.event_time) - Date.parse(first.event_time)) / (Date.parse(last!.event_time) - Date.parse(first.event_time) || 1)},${185 - 160 * (b.close - low) / span}`).join(' ');
  return <Panel title={oos ? 'Regime out-of-sample outcomes' : diagnostic ? 'Market regime evidence' : 'Market price history'}>
    <form className="market-query" onSubmit={event => { event.preventDefault(); void load(); }}>
      <label>Provider<select value={provider} onChange={event => {
        setProvider(event.target.value); setAssetClass(providers.find(p => p.provider === event.target.value)?.supported_asset_classes[0] ?? '');
      }}>
        {!selected && <option value={provider}>{provider} · unavailable</option>}
        {providers.map(p => <option key={p.provider} value={p.provider} disabled={!p.available}>{p.provider} · {p.mode}</option>)}
      </select></label>
      <label>Asset class<select value={assetClass} onChange={event => setAssetClass(event.target.value)}>
        {selected?.supported_asset_classes.map(asset => <option key={asset} value={asset}>{asset}</option>)}
      </select></label>
      <label>Symbol<input value={symbol} maxLength={64} required pattern="[A-Za-z0-9._:/-]+" onChange={event => setSymbol(event.target.value)} /></label>
      <label>History window<select value={windowHours} onChange={event => setWindowHours(event.target.value)}>
        <option value="1">Last hour</option><option value="24">Last day</option><option value="720">Last 30 days</option>
      </select></label>
      <button type="submit" disabled={loading || !authorization.trim() || !selected?.available || !selected.supported_asset_classes.includes(assetClass) || !symbol.trim()}>{oos ? 'Run out-of-sample check' : diagnostic ? 'Run regime diagnostic' : 'Load price history'}</button>
    </form>
    <p className="muted">Native provider candles; no fabricated interval or live-price claim. Use provider symbols (BTC-USD, BTCUSDT, AAPL.US). Price history is fetched only on request.</p>
    {loading && <p role="status">Loading market bars…</p>}{error && <p role="alert">{error}</p>}
    {!data && !regime && !loading && !error && <p>{oos ? 'Out-of-sample outcomes unavailable. Load a longer provider history to evaluate causal regime labels against next-bar outcomes.' : diagnostic ? 'Market regime unavailable. Load at least 21 provider bars to run a descriptive research diagnostic.' : 'No price history loaded.'}</p>}
    {regime && oos && <>
      <h3>Causal regime labels vs next-bar outcomes</h3>
      <Metrics values={[
        ['Source', `${provider} · ${textValue(regime.source_mode)}`],
        ['Evaluated observations', count(regime.evaluated_observations)],
        ['History observations', count(regime.history_observations)],
        ['Overall mean next log return', object(regime.overall)?.mean_next_log_return === null ? 'Unavailable' : String(object(regime.overall)?.mean_next_log_return)],
        ['Trending observations', count(object(object(regime.by_regime)?.trending)?.observations)],
        ['Ranging observations', count(object(object(regime.by_regime)?.ranging)?.observations)],
        ['Stressed observations', count(object(object(regime.by_regime)?.stressed)?.observations)],
      ]}/>
      <p>Method: {textValue(regime.method)} · Bars SHA-256: {textValue(regime.bars_sha256)}</p>
      <p className="muted">Descriptive next-bar outcomes with overlapping windows. Thresholds were not fitted on this history; no statistical significance, predictive approval, or independent model approval is asserted.</p>
    </>}
    {regime && !oos && <>
      <h3>Descriptive regime: {textValue(regime.label)}</h3>
      <Metrics values={[
        ['Source', `${provider} · ${textValue(regime.source_mode)}`], ['Observations', count(regime.observations)],
        ['Per-observation volatility', String(regime.per_observation_volatility)], ['Directional efficiency', String(regime.directional_efficiency)],
        ['Maximum drawdown', String(regime.max_drawdown)], ['Last event time', textValue(regime.last_event_time)],
      ]}/>
      <p>Method: {textValue(regime.method)} · Bars SHA-256: {textValue(regime.bars_sha256)}</p>
      <p className="muted">Describes the requested historical observations. No annualization, liquidity inference, profitable forecast, out-of-sample validation or independent model approval is asserted.</p>
    </>}
    {data && <>
      <p>Source: {data.provider} · {data.mode.toUpperCase()} · {data.symbol} · {data.bars.length} bars</p>
      <p>Requested window: {data.window_start} to {data.window_end}</p>
      <p>Entitlement: {textValue(data.entitlement).replaceAll('_', ' ')}</p>
      {!last ? <p>No bars returned for this window. No price is available.</p> : <>
        <Metrics values={[
          ['Last recorded close', String(last.close)], ['Bar time (UTC)', last.event_time],
          ['Available at', last.available_at], ['Last bar volume', String(last.volume)],
        ]}/>
        <svg role="img" aria-label={`${data.symbol} recorded closing prices`} viewBox="0 0 720 230" className="dashboard-chart">
          <text x="20" y="14">{high.toPrecision(7)}</text><text x="20" y="214">{low.toPrecision(7)}</text>
          <polyline points={points} fill="none" stroke="#35d6ec" strokeWidth="2"/>
          {bars.length === 1 && <circle cx="20" cy="185" r="4" fill="#35d6ec"/>}
        </svg>
        <p>Chart: last {bars.length} returned bars. History snapshot; refresh manually for a new observation.</p>
        <div className="dashboard-table"><table><caption>Latest 20 provider bars</caption><thead><tr><th scope="col">Time (UTC)</th><th scope="col">Open</th><th scope="col">High</th><th scope="col">Low</th><th scope="col">Close</th><th scope="col">Volume</th></tr></thead>
          <tbody>{data.bars.slice(-20).map(bar => <tr key={bar.event_time}><td>{bar.event_time}</td><td>{bar.open}</td><td>{bar.high}</td><td>{bar.low}</td><td>{bar.close}</td><td>{bar.volume}</td></tr>)}</tbody></table></div>
      </>}
    </>}
  </Panel>;
}

// Colourful overview hero (photo-inspired layout) wired only to the
// real backend snapshot. Every value is fail-closed: missing or
// unverified data renders "Unavailable", never a demo number. There
// is no geo telemetry, P2P trade feed, order book or trust score in
// the pipeline, so those panels say the source is not connected
// instead of inventing peers, trades or scores.
function WorldMapArt() {
  // Detailed decorative world map (photo layout): real continent
  // coastline outlines projected from lon/lat, dotted glowing land
  // texture and regional colours. There is no geo telemetry in the
  // pipeline, so no peer dots, routes or counts are drawn; region
  // labels carry no numbers and the arcs are artwork only.
  type LonLat = [number, number][];
  const continents: { name: string; grad: string; label: [number, number]; coast: LonLat }[] = [
    { name: 'North America', grad: 'osiris-americas', label: [-102, 42], coast: [
      [-168,66],[-160,71],[-145,70],[-135,69],[-125,70],[-115,68],[-105,68],[-95,69],[-88,66],[-82,66],
      [-78,62],[-80,58],[-85,55],[-92,57],[-94,52],[-90,48],[-84,47],[-79,44],[-76,44],[-70,42],[-74,40],
      [-76,35],[-80,32],[-81,26],[-80,25],[-84,30],[-89,30],[-94,29],[-97,26],[-97,22],[-94,18],[-90,21],
      [-87,21],[-88,16],[-83,9],[-79,9],[-83,15],[-90,14],[-97,16],[-102,18],[-105,20],[-110,24],[-114,29],
      [-117,33],[-122,37],[-124,42],[-124,47],[-130,54],[-140,60],[-152,60],[-162,58],[-168,66]] },
    { name: 'South America', grad: 'osiris-americas', label: [-60,-18], coast: [
      [-79,9],[-75,11],[-72,12],[-64,11],[-60,8],[-52,5],[-50,0],[-44,-3],[-35,-8],[-39,-13],[-39,-17],
      [-41,-23],[-48,-26],[-52,-33],[-57,-38],[-62,-39],[-65,-41],[-65,-45],[-67,-50],[-69,-52],[-71,-54],
      [-74,-50],[-74,-44],[-73,-37],[-72,-30],[-70,-20],[-70,-18],[-75,-15],[-77,-12],[-80,-5],[-80,1],[-77,4],[-79,9]] },
    { name: 'Europe', grad: 'osiris-europe', label: [16,50], coast: [
      [-9,37],[-9,43],[-2,44],[-5,48],[0,49],[2,51],[5,53],[8,55],[8,57],[11,58],[5,59],[5,61],
      [10,64],[14,67],[18,69],[25,71],[31,70],[40,66],[35,60],[32,56],[28,50],[28,45],[24,42],
      [23,36],[22,37],[19,40],[16,38],[18,40],[15,44],[12,46],[10,44],[7,44],[3,43],[0,39],
      [-2,37],[-6,36],[-9,37]] },
    { name: 'Africa', grad: 'osiris-africa', label: [20,4], coast: [
      [-6,35],[0,36],[10,37],[11,34],[20,32],[30,31],[32,31],[34,28],[35,24],[37,22],[39,20],[40,15],
      [43,12],[48,11],[51,12],[48,5],[42,-2],[40,-8],[39,-14],[36,-20],[33,-26],[28,-33],[20,-35],
      [17,-32],[14,-22],[12,-18],[13,-12],[9,-1],[9,4],[4,6],[-2,5],[-8,5],[-13,8],[-17,15],[-17,21],
      [-16,24],[-13,28],[-10,31],[-6,35]] },
    { name: 'Middle East', grad: 'osiris-europe', label: [46,26], coast: [
      [34,28],[36,36],[42,37],[44,38],[48,38],[50,37],[54,36],[57,35],[61,25],[59,22],[55,24],[52,25],
      [50,29],[48,30],[50,26],[54,24],[58,23],[55,17],[52,15],[45,12],[43,12],[40,15],[39,20],[37,22],
      [35,24],[34,28]] },
    { name: 'Asia', grad: 'osiris-asia', label: [88,46], coast: [
      [30,70],[45,68],[66,69],[80,73],[100,77],[120,73],[140,72],[160,70],[178,70],[178,66],
      [170,66],[162,60],[158,52],[150,60],[142,54],[141,50],[138,46],[135,45],[132,43],[127,40],
      [129,38],[126,35],[122,37],[120,34],[122,31],[118,25],[114,22],[110,20],[108,16],[109,13],
      [107,11],[104,9],[101,6],[103,1],[100,6],[98,10],[97,16],[94,17],[92,16],[91,22],[88,22],
      [84,18],[80,15],[77,8],[76,10],[72,19],[66,25],[61,25],[57,35],[54,38],[48,42],[41,41],
      [36,41],[28,41],[30,50],[30,60],[30,70]] },
    { name: 'Oceania', grad: 'osiris-oceania', label: [134,-25], coast: [
      [113,-22],[114,-28],[115,-34],[118,-35],[124,-33],[130,-32],[135,-35],[138,-36],[140,-38],[145,-38],
      [150,-37],[153,-32],[153,-27],[151,-24],[149,-20],[146,-19],[143,-15],[142,-11],[142,-14],[141,-17],
      [136,-15],[136,-12],[132,-11],[130,-13],[126,-14],[122,-17],[118,-20],[114,-22],[113,-22]] },
  ];
  const islands: { grad: string; coast: LonLat }[] = [
    { grad: 'osiris-americas', coast: [[-58,64],[-45,60],[-32,68],[-22,70],[-25,76],[-40,80],[-55,76],[-58,70],[-58,64]] }, // Greenland
    { grad: 'osiris-europe', coast: [[-5,50],[-3,53],[-5,55],[-3,58],[-1,57],[1,52],[1,51],[-5,50]] }, // Britain
    { grad: 'osiris-europe', coast: [[-10,52],[-6,52],[-6,55],[-8,55],[-10,54],[-10,52]] }, // Ireland
    { grad: 'osiris-europe', coast: [[-22,64],[-14,64],[-14,66],[-22,66],[-22,64]] }, // Iceland
    { grad: 'osiris-africa', coast: [[44,-16],[49,-13],[50,-18],[47,-24],[45,-25],[44,-20],[44,-16]] }, // Madagascar
    { grad: 'osiris-asia', coast: [[130,31],[133,34],[137,35],[140,36],[141,40],[142,44],[140,43],[139,38],[135,34],[131,33],[130,31]] }, // Japan
    { grad: 'osiris-asia', coast: [[95,5],[100,0],[104,-3],[106,-6],[102,-4],[97,2],[95,5]] }, // Sumatra
    { grad: 'osiris-asia', coast: [[109,1],[113,4],[117,6],[119,1],[116,-3],[111,-2],[109,1]] }, // Borneo
    { grad: 'osiris-asia', coast: [[131,-1],[136,-2],[141,-3],[146,-6],[150,-9],[147,-9],[142,-8],[136,-7],[132,-4],[131,-1]] }, // New Guinea
    { grad: 'osiris-asia', coast: [[120,18],[122,16],[121,13],[123,10],[122,7],[120,10],[120,14],[120,18]] }, // Philippines
    { grad: 'osiris-oceania', coast: [[167,-45],[170,-43],[173,-41],[176,-38],[178,-37],[175,-37],[172,-41],[169,-46],[167,-45]] }, // New Zealand
    { grad: 'osiris-asia', coast: [[80,6],[82,9],[80,10],[80,6]] }, // Sri Lanka
  ];
  const px = (lon: number) => ((lon + 180) / 360) * 1000;
  const py = (lat: number) => ((78 - lat) / 138) * 470;
  const path = (coast: LonLat) => coast.map(([lon, lat], i) =>
    `${i === 0 ? 'M' : 'L'}${px(lon).toFixed(1)} ${py(lat).toFixed(1)}`).join(' ') + ' Z';
  const arcs: [number, number, number, number][] = [
    [-100, 40, 15, 50], [15, 50, 80, 32], [80, 32, 135, -26], [-100, 40, -60, -18],
    [15, 50, 22, 2], [-74, 40, 46, 26], [46, 26, 118, 30],
  ];
  return <svg className="world-map-art" viewBox="0 0 1000 470" aria-hidden="true" focusable="false">
    <defs>
      <linearGradient id="osiris-americas" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stopColor="#22d3ee"/><stop offset="1" stopColor="#2563eb"/>
      </linearGradient>
      <linearGradient id="osiris-europe" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stopColor="#fbbf24"/><stop offset="1" stopColor="#f97316"/>
      </linearGradient>
      <linearGradient id="osiris-africa" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stopColor="#f59e0b"/><stop offset="1" stopColor="#db2777"/>
      </linearGradient>
      <linearGradient id="osiris-asia" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stopColor="#a78bfa"/><stop offset=".55" stopColor="#e879f9"/><stop offset="1" stopColor="#7c3aed"/>
      </linearGradient>
      <linearGradient id="osiris-oceania" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stopColor="#34d399"/><stop offset="1" stopColor="#0891b2"/>
      </linearGradient>
      <pattern id="osiris-land-dots" width="7" height="7" patternUnits="userSpaceOnUse">
        <circle cx="2" cy="2" r="1.35" fill="#e0f2fe" fillOpacity=".85"/>
      </pattern>
      <filter id="osiris-land-glow" x="-8%" y="-8%" width="116%" height="116%">
        <feGaussianBlur stdDeviation="3.2" result="blur"/>
        <feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>
      </filter>
      <clipPath id="osiris-land-clip">
        {continents.map(c => <path key={c.name} d={path(c.coast)}/>)}
        {islands.map((isle, i) => <path key={i} d={path(isle.coast)}/>)}
      </clipPath>
    </defs>
    <g filter="url(#osiris-land-glow)">
      {continents.map(c => <path key={c.name} d={path(c.coast)} fill={`url(#${c.grad})`}
        fillOpacity=".5" stroke="#bae6fd" strokeOpacity=".8" strokeWidth="1.1"/>)}
      {islands.map((isle, i) => <path key={i} d={path(isle.coast)} fill={`url(#${isle.grad})`}
        fillOpacity=".55" stroke="#bae6fd" strokeOpacity=".8" strokeWidth="1"/>)}
    </g>
    <rect x="0" y="0" width="1000" height="470" fill="url(#osiris-land-dots)" clipPath="url(#osiris-land-clip)" opacity=".55"/>
    {arcs.map(([x1, y1, x2, y2], i) => <path key={i} className="world-map-arc"
      d={`M${px(x1)} ${py(y1)} Q${(px(x1) + px(x2)) / 2} ${Math.min(py(y1), py(y2)) - 70} ${px(x2)} ${py(y2)}`}
      fill="none" stroke="#7dd3fc" strokeOpacity=".45" strokeWidth="1.3" strokeDasharray="3 5"/>)}
    {continents.map(c => <text key={c.name} x={px(c.label[0])} y={py(c.label[1])} textAnchor="middle">{c.name}</text>)}
  </svg>;
}

function OverviewHero({ data, chart }: { data: Dashboard; chart?: React.ReactNode }) {
  const node = object(data.network.local_live_node), peers = object(data.network.peer_health);
  const archive = object(data.keyless_archive);
  const paper = data.paper;
  const verified = paper?.source_ledger === 'canonical_execution' && paper.initialized === true
    && object(paper.reconciliation)?.passed === true;
  const pnl = verified ? object(paper.pnl) : null;
  const equity = verified && paper?.marks_available === true ? amount(pnl?.equity) : 'Unavailable';
  const keylessUsable = archive?.signals_allowed === true && archive.fresh === true && archive.chain_verified === true;
  const mapStats: [string, string][] = [
    ['Local connected peers', node?.status === 'observed' ? count(node.connected_peers) : 'Unavailable'],
    ['Enrolled peers', peers?.status === 'enrolled_registry' ? count(peers.peer_count) : 'Unavailable'],
    ['Risk flags', data.risk ? count(data.risk.flag_count) : 'Unavailable'],
    ['Keyless freshness', archive ? textValue(archive.freshness_status) : 'Unavailable'],
    ['Keyless signals', archive ? (keylessUsable ? 'Allowed (fresh keyless data)' : 'Withheld') : 'Unavailable'],
  ];
  return <section className="overview-hero" aria-label="Network overview">
    <div className="overview-grid">
      <section className="overview-card overview-map" aria-label="Peer map">
        <div className="overview-card-head"><div><h3>Global P2P Network</h3>
          <p className="overview-sub">Peer location telemetry unavailable — map is decorative, no peer dots or counts without an evidenced geo source; enrollment is not a live peer count.</p></div>
          <span className="overview-badge">Paper Trading · live execution disabled</span></div>
        <WorldMapArt/>
        <dl className="overview-map-stats">{mapStats.map(([label, value]) =>
          <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
      </section>
      <section className="overview-card overview-portfolio" aria-label="Paper portfolio summary">
        <h3>Paper Portfolio</h3>
        {equity === 'Unavailable'
          ? <p role="status">Verified paper equity unavailable. Balances are withheld until the canonical ledger reconciles with fresh marks; no demo balance is shown.</p>
          : <><p className="overview-sub">Verified paper equity</p>
            <p className="overview-big">{equity}</p>
            <Metrics values={[['Realized P&L', amount(pnl?.realized)], ['Paper fills', count(paper?.fill_count)]]}/></>}
        <p className="muted">Simulated ledger only. No real money, no broker account.</p>
      </section>
      <div className="overview-chart-slot">{chart ?? <section className="overview-card" aria-label="Market chart">
        <h3>Market Chart</h3><p role="status">Chart unavailable for this role. Provider candles load only with research access.</p></section>}</div>
      <section className="overview-card overview-trades" aria-label="P2P activity">
        <h3>Live P2P Trades</h3>
        <p role="status">Source not connected. Peer trades are not in the pipeline, so none are displayed.</p>
      </section>
      <section className="overview-card overview-risk" aria-label="Risk overview">
        <h3>Risk Overview</h3>
        {data.risk ? <>
          <div className="risk-gauge" aria-hidden="true"><span>{count(data.risk.flag_count)}</span></div>
          <Metrics values={[['Risk flags', count(data.risk.flag_count)], ['Risk gate', textValue(data.risk.risk_gate)]]}/>
        </> : <p role="status">Risk data unavailable for this role.</p>}
        <p className="muted">No portfolio health score is calculated or shown.</p>
      </section>
      <section className="overview-card overview-orderbook" aria-label="P2P order book">
        <h3>P2P Order Book</h3>
        <p role="status">Source not connected. A P2P order book is not in the pipeline, so no bids or asks are displayed.</p>
      </section>
      <section className="overview-card overview-markets" aria-label="Top markets summary">
        <h3>Top Peer Markets</h3>
        <p className="overview-sub">Configured providers only — no peer volume source is connected, so no volumes or peer counts are shown.</p>
        <ul className="overview-provider-list">{data.providers.slice(0, 5).map(p =>
          <li key={p.provider}><span>{p.provider}</span><span>{p.mode} · {p.available ? 'Configured' : 'Unavailable'}</span></li>)}</ul>
      </section>
      <section className="overview-card overview-trust" aria-label="Network trust">
        <h3>Network Trust Score</h3>
        <p role="status">Source not connected. No trust score is calculated; verified-peer and escrow claims are not asserted.</p>
        <Metrics values={[
          ['Registered feed entitlements', count(data.feeds.adapter_count)],
          ['Keyless licensed', 'No (licensed=false)'],
          ['Peer relay', 'Not authorized'],
        ]}/>
      </section>
    </div>
  </section>;
}

export function DashboardWorkspace({ page, authorization, onAuthorization }: {
  page: string; authorization: string; onAuthorization: (value: string) => void;
}) {
  // Quickstart auto-connect: on a loopback dev page with no manual
  // authorization, try one header-less snapshot load. It only succeeds
  // when quickstart minted the analyst token and the Vite dev proxy
  // injects it server-side; the browser never holds the token. Any
  // failure leaves the manual Connect box exactly as before.
  const [autoConnected, setAutoConnected] = useState(false);
  const [autoTrying, setAutoTrying] = useState(false);
  const autoDisabled = useRef(false);
  useEffect(() => {
    if (authorization.trim() || autoDisabled.current) return;
    if (!import.meta.env.DEV) return;
    if (!['127.0.0.1', 'localhost', '::1', '[::1]'].includes(window.location.hostname)) return;
    // Retry for up to ~2 minutes: the tab is often opened (or HMR
    // reloads it) before the API child finishes starting, and one
    // failed probe used to leave the old Connect box forever with no
    // hint. Manual Connect or Disconnect stops the retries.
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;
    let attempts = 0;
    setAutoTrying(true);
    const probe = () => {
      if (stopped || autoDisabled.current) return;
      attempts += 1;
      controller = new AbortController();
      const timeout = setTimeout(() => controller?.abort(), 12_000);
      readApi('/dashboard', QUICKSTART_AUTO_CONNECT, controller.signal)
        .then(value => {
          if (stopped) return;
          // HTTP success means the proxy injected the minted token.
          // A payload parse failure is surfaced by useDashboard below
          // instead of silently swallowing the connection here.
          try { parseDashboard(value); } catch { /* surfaced below */ }
          setAutoConnected(true);
          setAutoTrying(false);
        })
        .catch(() => {
          if (stopped || autoDisabled.current) return;
          if (attempts >= 40) { setAutoTrying(false); return; }
          timer = setTimeout(probe, 3_000);
        })
        .finally(() => clearTimeout(timeout));
    };
    probe();
    return () => { stopped = true; if (timer) clearTimeout(timer); controller?.abort(); };
    // Probing starts on mount; a manual authorization change is handled
    // by the effective value below, not by re-probing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const effectiveAuthorization = authorization.trim()
    ? authorization
    : autoConnected ? QUICKSTART_AUTO_CONNECT : '';
  const { data, error, loading, refresh } = useDashboard(effectiveAuthorization);
  const [input, setInput] = useState('');
  const market = ['Dashboard', 'Live Markets', 'Global Markets'].includes(page);
  return <div className="dashboard-workspace">
    {data && effectiveAuthorization.trim() ? <section className="panel dashboard-connection dashboard-connection-slim" aria-label="Dashboard connection">
      <span className="connection-dot" aria-hidden="true"/>
      <p>{autoConnected && !authorization.trim()
        ? 'Auto-connected via quickstart (analyst, paper-only). The token stays on this computer.'
        : `Connected · Role: ${data.role} · paper-only`}</p>
      <p>Backend snapshot: {data.generated_at} · Live execution disabled · refreshes every 30 seconds</p>
      <button type="button" disabled={loading} onClick={refresh}>Refresh dashboard</button>
      <button type="button" onClick={() => { autoDisabled.current = true; setAutoConnected(false); setAutoTrying(false); onAuthorization(''); }}>Disconnect dashboard</button>
      <details className="manual-token"><summary>Manual token</summary>
        <form onSubmit={event => { event.preventDefault(); onAuthorization(input.trim()); setInput(''); }}>
          <label htmlFor="dashboard-auth">Dashboard authorization<input id="dashboard-auth" type="password" autoComplete="off" value={input} onChange={event => setInput(event.target.value)} placeholder="Role token or MFA Session" /></label>
          <button disabled={!input.trim()} type="submit">Connect dashboard</button>
        </form>
        <p>Authorization stays in memory for this tab; unavailable data is withheld.</p>
      </details>
      {loading && <p role="status">Loading dashboard…</p>}{error && <p role="alert">{error}</p>}
    </section> : <section className="panel dashboard-connection" aria-label="Dashboard connection">
      <form onSubmit={event => { event.preventDefault(); onAuthorization(input.trim()); setInput(''); }}>
        <label htmlFor="dashboard-auth">Dashboard authorization<input id="dashboard-auth" type="password" autoComplete="off" value={input} onChange={event => setInput(event.target.value)} placeholder="Role token or MFA Session" /></label>
        <button disabled={!input.trim()} type="submit">Connect dashboard</button>
      </form>
      <button type="button" disabled={!effectiveAuthorization.trim() || loading} onClick={refresh}>Refresh dashboard</button>
      <button type="button" disabled={!effectiveAuthorization.trim()} onClick={() => { autoDisabled.current = true; setAutoConnected(false); setAutoTrying(false); onAuthorization(''); }}>Disconnect dashboard</button>
      <p>Authorization stays in memory for this tab. Snapshots refresh every 30 seconds; unavailable data is withheld.</p>
      {autoTrying && !effectiveAuthorization.trim() && <p role="status">Auto-connect try ho raha hai… (quickstart se khud connect hoga, token daalne ki zaroorat nahi)</p>}
      {!autoTrying && !effectiveAuthorization.trim() && <p>Connect with configured authorization to load backend data.</p>}
      {loading && <p role="status">Loading dashboard…</p>}{error && <p role="alert">{error}</p>}
    </section>}
    {page === 'Live Markets' && <LiveCryptoTape/>}
    {data && <>
      {page === 'Dashboard' && <LiveCryptoTape/>}
      {page === 'Dashboard' && <OverviewHero data={data} chart={data.research_access === 'allowed'
        ? <MarketBars authorization={effectiveAuthorization} providers={data.providers} defaultProvider={data.connection_options?.preferences.data_provider}/>
        : undefined}/>}
      <div className="dashboard-grid">
        {['Dashboard', 'Paper Trading'].includes(page) && <PaperAccount data={data}/>}
        {['Dashboard', 'Paper Trading'].includes(page) && <Portfolio data={data}/>}
        {['Dashboard', 'Risk Management'].includes(page) && <Risk data={data}/>}
        {['Dashboard', 'Global Markets', 'Live Markets'].includes(page) && <Feeds data={data}/>}
        {['Dashboard', 'Global Markets'].includes(page) && <KeylessArchive data={data}/>}
        {page === 'Dashboard' && <Network data={data}/>}
        {page === 'Dashboard' && data.research_access === 'allowed' && <SystemsStatusPanel authorization={effectiveAuthorization}/>}
        {page === 'Dashboard' && <ControlPlaneStatusPanel authorization={effectiveAuthorization}/>}
        {['Dashboard', 'Risk Management'].includes(page) && <IncidentsPanel authorization={effectiveAuthorization}/>}
        {page === 'Dashboard' && data.research_access === 'allowed' && <JobsPanel authorization={effectiveAuthorization}/>}
        {page === 'Dashboard' && data.research_access === 'allowed' && <ExperimentsPanel authorization={effectiveAuthorization}/>}
        {['Dashboard', 'Global Markets'].includes(page) && data.research_access === 'allowed' && <KeylessFreshnessPanel authorization={effectiveAuthorization}/>}
        {page === 'Dashboard' && <ApiHealthPanel authorization={effectiveAuthorization}/>}
        {page === 'Dashboard' && data.research_access === 'allowed' && <DedicatedSystemsPanel authorization={effectiveAuthorization}/>}
        {page === 'Dashboard' && data.research_access === 'allowed' && <DurableStoragePanel authorization={effectiveAuthorization}/>}
        {page === 'Dashboard' && <MetricsPanel authorization={effectiveAuthorization}/>}
        {['Dashboard', 'Risk Management'].includes(page) && ['operator', 'security_admin'].includes(data.role) && <CommandCentrePanel authorization={effectiveAuthorization}/>}
        {['Dashboard', 'Paper Trading'].includes(page) && data.research_access === 'allowed' && <AttributionPanel authorization={effectiveAuthorization}/>}
        {['Dashboard', 'Paper Trading'].includes(page) && data.research_access === 'allowed' && <ExecutionTcaPanel authorization={effectiveAuthorization}/>}
        {page === 'Dashboard' && data.research_access === 'allowed' && <RecordLookupPanel authorization={effectiveAuthorization}/>}
        {/* 41 formerly shared-token routes, now role-RBAC: research
            groups mount only when research_access is allowed (explicit
            denied panel otherwise); p2p/audit only for an
            operator/security_admin session. */}
        {['Dashboard', 'Global Markets'].includes(page) && (data.research_access === 'allowed'
          ? <RbacGroupPanel group="market" authorization={effectiveAuthorization}/>
          : <RbacDeniedPanel group="market" requirement="Market data routes require research-read access."/>)}
        {['Dashboard', 'Paper Trading'].includes(page) && (data.research_access === 'allowed'
          ? <RbacGroupPanel group="paper" authorization={effectiveAuthorization}/>
          : <RbacDeniedPanel group="paper" requirement="Paper execution routes require research-read access."/>)}
        {page === 'Dashboard' && (data.research_access === 'allowed'
          ? <RbacGroupPanel group="platform" authorization={effectiveAuthorization}/>
          : <RbacDeniedPanel group="platform" requirement="Platform and data routes require research-read access."/>)}
        {page === 'Dashboard' && (data.research_access === 'allowed'
          ? <RbacGroupPanel group="research-prod" authorization={effectiveAuthorization}/>
          : <RbacDeniedPanel group="research-prod" requirement="Research and prod routes require research-read access."/>)}
        {['Dashboard', 'Global Markets'].includes(page) && (data.research_access === 'allowed'
          ? <RbacGroupPanel group="feed" authorization={effectiveAuthorization}/>
          : <RbacDeniedPanel group="feed" requirement="Feed diagnostics require research-read access."/>)}
        {['Dashboard', 'Risk Management'].includes(page) && (['operator', 'security_admin'].includes(data.role)
          ? <RbacGroupPanel group="p2p-audit" authorization={effectiveAuthorization}/>
          : <RbacDeniedPanel group="p2p-audit" requirement="P2P status/nodes require operations scope and durable audit verification requires security scope (operator or security_admin session)."/>)}
        {['Dashboard', 'AI Signals', 'Paper Trading'].includes(page) && <Signals data={data}/>}
      </div>
      {page === 'Paper Trading' && data.research_access === 'allowed' &&
        <PaperPipelinePanel authorization={effectiveAuthorization}/>}
      {market && page !== 'Dashboard' && data.research_access === 'allowed' && <MarketBars authorization={effectiveAuthorization} providers={data.providers} defaultProvider={data.connection_options?.preferences.data_provider}/>}
      {['Options Chain', 'Market Regime', 'News & Sentiment'].includes(page) && data.research_access !== 'allowed' ? <p>Access denied for this role.</p> : <>
        {page === 'Options Chain' && <SourceViews kind="options" authorization={effectiveAuthorization}/>}
        {page === 'Market Regime' && <MarketBars authorization={effectiveAuthorization} providers={data.providers} defaultProvider={data.connection_options?.preferences.data_provider} diagnostic/>}
        {page === 'Market Regime' && data.research_access === 'allowed' && <MarketBars authorization={effectiveAuthorization} providers={data.providers} defaultProvider={data.connection_options?.preferences.data_provider} oos/>}
        {page === 'News & Sentiment' && <><SourceViews kind="news" authorization={effectiveAuthorization}/><IntelligencePanel authorization={effectiveAuthorization}/></>}
      </>}
      {page === 'Dashboard' && <p className="muted">Options, volatility surfaces, regime labels, news and strategy performance appear only when an evidenced source is connected. Research results are available in Reports.</p>}
    </>}
  </div>;
}
