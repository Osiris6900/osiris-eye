import { useEffect, useRef, useState } from 'react';
import { amount, count, object, readApi, Row, rows, textValue } from './dashboardData';

/** Source-supplied links: https only, parseable, no embedded credentials. */
export function safeSourceUrl(value: unknown): string | null {
  if (typeof value !== 'string' || value.length > 2048 || /\s/.test(value)) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== 'https:' || !url.hostname || url.username || url.password) return null;
    return url.href;
  } catch {
    return null;
  }
}

export function SourceViews({ kind, authorization }: { kind: 'options' | 'news'; authorization: string }) {
  const [entity, setEntity] = useState(kind === 'options' ? 'NIFTY' : 'GLOBAL');
  const [data, setData] = useState<Row | null>(null), [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const generation = useRef(0), active = useRef<AbortController | null>(null);
  useEffect(() => {
    generation.current += 1; active.current?.abort(); setData(null); setError(''); setLoading(false);
    return () => { generation.current += 1; active.current?.abort(); };
  }, [kind, authorization, entity]);
  async function load() {
    const current = ++generation.current;
    active.current?.abort();
    const controller = new AbortController(); active.current = controller;
    const timeout = setTimeout(() => controller.abort(), 12_000);
    setData(null); setError(''); setLoading(true);
    try {
      const requested = entity.trim().toUpperCase();
      const result = object(await readApi(`/market/views/${kind}?${new URLSearchParams({ entity: requested, limit: kind === 'options' ? '5' : '30' })}`, authorization, controller.signal));
      const asOf = typeof result?.as_of === 'string' && /(?:Z|[+-]\d{2}:\d{2})$/.test(result.as_of)
        ? Date.parse(result.as_of) : NaN;
      // Record lineage is all-or-nothing (#415): a headline/quote whose
      // id, source, rights reference or record hash is missing or
      // unbounded, or whose event/available stamps are timezone-less
      // (local-time guesses, not point-in-time evidence), is not a
      // traceable record and rejects the whole snapshot.
      const label = (value: unknown, max: number) =>
        typeof value === 'string' && value.trim().length > 0 && value.length <= max &&
        !/[\u0000-\u001f\u007f]/.test(value);
      // Expiry must be a real calendar date: 2026-02-31 matches the
      // shape regex yet is not an options expiry.
      const expiryOk = (value: unknown) => {
        if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
        const [y, m, d] = value.split('-').map(Number);
        const date = new Date(Date.UTC(y, m - 1, d));
        return date.getUTCFullYear() === y && date.getUTCMonth() === m - 1 && date.getUTCDate() === d;
      };
      const instant = (value: unknown) =>
        typeof value === 'string' && value.length <= 64 &&
        /(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? Date.parse(value) : NaN;
      const recordIds = Array.isArray(result?.records)
        ? result.records.map(item => object(item)?.id) : [];
      if (!result || result.kind !== kind || result.entity !== requested || result.live_execution !== false ||
          // as_of anchors freshness: an unparseable/timezone-less/future
          // stamp cannot support a "current snapshot" claim.
          !Number.isFinite(asOf) || asOf > Date.now() + 5000 ||
          !['available', 'unavailable'].includes(String(result.status)) || !Array.isArray(result.records) || result.records.length > 100 ||
          new Set(recordIds).size !== recordIds.length ||
          !result.records.every(item => {
            const record = object(item);
            if (!record) return false;
            const payload = object(record.payload);
            const eventAt = instant(record.event_time), availableAt = instant(record.available_at);
            const payloadOk = !!payload && (kind === 'news'
              ? label(payload.title, 500)
              : label(payload.underlying, 128) && label(payload.currency, 16) &&
                expiryOk(payload.expiry) &&
                Array.isArray(payload.contracts) && payload.contracts.length <= 1000 &&
                payload.contracts.every(contract => {
                  const row = object(contract);
                  if (!row || !label(row.symbol, 128) || !label(row.option_type, 32)) return false;
                  // A quote with a crossed book (bid above ask), a
                  // negative strike/bid/ask or negative volume/open
                  // interest is not a market observation; rendering
                  // it as one would fabricate a tradable-looking
                  // price. Reject the snapshot whole, fail-closed.
                  const quote = (value: unknown) =>
                    amount(value) !== 'Unavailable' ? Number(value) : NaN;
                  const strike = quote(row.strike), bid = quote(row.bid), ask = quote(row.ask);
                  const tally = (value: unknown) =>
                    typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
                  return strike > 0 && bid >= 0 && ask >= bid &&
                    tally(row.volume) && tally(row.open_interest);
                }));
            return record.kind === kind && record.entity === requested && record.live_execution === false &&
              label(record.id, 256) && label(record.source, 256) &&
              label(record.rights_reference, 512) &&
              typeof record.record_sha256 === 'string' &&
              /^[0-9a-f]{64}$/.test(record.record_sha256) &&
              ['synthetic', 'operator_licensed'].includes(String(record.source_mode)) && payloadOk &&
              Number.isFinite(eventAt) && Number.isFinite(availableAt) &&
              eventAt <= availableAt && availableAt <= asOf + 5000;
          }) || (result.status === 'unavailable' && result.records.length !== 0)) throw new Error('Invalid source snapshot.');
      if (current === generation.current && !controller.signal.aborted) setData(result);
    } catch (failure) {
      if (current === generation.current) setError(controller.signal.aborted ? 'Source request timed out.' : failure instanceof Error ? failure.message : 'Source unavailable.');
    } finally { clearTimeout(timeout); if (current === generation.current) setLoading(false); }
  }
  const records = rows(data?.records), title = kind === 'options' ? 'Options chain source' : 'News & sentiment sources';
  return <section className="panel dashboard-panel" aria-label={title} aria-busy={loading}>
    <div className="panel-head"><h2>{title}</h2></div>
    <form className="market-query" onSubmit={event => { event.preventDefault(); void load(); }}>
      <label>{kind === 'options' ? 'Underlying' : 'News universe'}<input required maxLength={128} autoComplete="off" spellCheck={false} value={entity} onChange={event => setEntity(event.target.value)}/></label>
      <button disabled={loading || !authorization.trim() || !entity.trim()} type="submit">Load {kind === 'options' ? 'option snapshots' : 'news snapshots'}</button>
    </form>
    {loading && <p role="status">Loading source snapshots…</p>}{error && <p role="alert">{error}</p>}
    {/* Not-loaded, unavailable and available-but-empty are different
        states; only a validated empty snapshot may say "no records". */}
    {!loading && !error && !data && <p role="status">{kind === 'options' ? 'Options chain unavailable' : 'News and sentiment unavailable'} until a snapshot is loaded. Nothing is assumed available before then.</p>}
    {!loading && data?.status === 'unavailable' && <p>{kind === 'options' ? 'Options chain unavailable.' : 'News and sentiment unavailable.'} An allowed source must supply a current snapshot. No sample values replace missing data.</p>}
    {!loading && data?.status === 'available' && records.length === 0 && <p>No records in this snapshot. The source answered, but recorded nothing for this entity.</p>}
    {data && <p>Query as of: {textValue(data.as_of)} · {records.length} records · {textValue(data.reason, 'Available')}
      {Date.now() - Date.parse(String(data.as_of)) > 15 * 60_000 && <> · <strong>Stale snapshot</strong> — treat as historical, not current.</>}</p>}
    {records.slice(0, 20).map((record, i) => {
      const payload = object(record.payload)!;
      const sourceUrl = kind === 'news' ? safeSourceUrl(payload.url) : null;
      return <article key={textValue(record.id, String(i))} className="source-record">
        <p><strong>{textValue(record.source)}</strong> · {record.source_mode === 'synthetic' ? 'SYNTHETIC' : 'OPERATOR DECLARED LICENCE'}</p>
        <p>Event: <time dateTime={textValue(record.event_time)}>{textValue(record.event_time)}</time> · Available: <time dateTime={textValue(record.available_at)}>{textValue(record.available_at)}</time></p>
        <p>Rights reference: {textValue(record.rights_reference)} · Independent rights verification pending</p>
        {kind === 'news' ? <>
          <h3>{textValue(payload.title)}</h3>
          {sourceUrl && <a href={sourceUrl} target="_blank" rel="noopener noreferrer">Original source</a>}
          <p>Source-supplied research sentiment: {typeof payload.sentiment === 'number' && Number.isFinite(payload.sentiment) && Math.abs(payload.sentiment) <= 1 ? payload.sentiment : 'Unavailable'}</p>
        </> : <>
          <h3>{textValue(payload.underlying)} · Expiry {textValue(payload.expiry)} · {textValue(payload.currency)}</h3>
          <div className="dashboard-table" tabIndex={0} role="region" aria-label="Recorded option quotes table"><table><caption>Recorded option quotes</caption><thead><tr><th scope="col">Contract</th><th scope="col">Type</th><th scope="col">Strike</th><th scope="col">Bid</th><th scope="col">Ask</th><th scope="col">Volume</th><th scope="col">Open interest</th></tr></thead>
            <tbody>{rows(payload.contracts).slice(0, 20).map((contract, j) => <tr key={j}><td>{textValue(contract.symbol)}</td><td>{textValue(contract.option_type)}</td><td>{amount(contract.strike)}</td><td>{amount(contract.bid)}</td><td>{amount(contract.ask)}</td><td>{count(contract.volume)}</td><td>{count(contract.open_interest)}</td></tr>)}</tbody></table></div>
          <p>Showing up to 20 contracts per record from this snapshot{rows(payload.contracts).length > 20 ? <>; {count(rows(payload.contracts).length - 20)} more not shown</> : null}. Quotes are historical observations; no order routing is available.</p>
        </>}
        <p className="muted">Record SHA-256: {textValue(record.record_sha256)}</p>
      </article>;
    })}
    {records.length > 20 && <p className="muted">Showing first 20 of {count(records.length)} records; {count(records.length - 20)} more not shown.</p>}
    <p className="muted">Source configuration is an operator declaration. A stored record does not prove vendor licensing, data authenticity, sentiment/model approval or permission to trade.</p>
  </section>;
}
