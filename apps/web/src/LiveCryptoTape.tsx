import { useEffect, useState } from 'react';
import { validateMarketObservation } from './marketDataGate';
import { pollWhenVisible } from './visibility';

const symbols = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT', 'XRPUSDT'];
const staleAfterMs = 30_000;
type Quote = { price: number; change: number; receivedAt: number };
type Status = 'connecting' | 'connected' | 'reconnecting';

export default function LiveCryptoTape({ compact = false }: { compact?: boolean } = {}) {
  const [quotes, setQuotes] = useState<Record<string, Quote>>({});
  const [status, setStatus] = useState<Status>('connecting');
  const [now, setNow] = useState(Date.now());

  useEffect(() => {
    let socket: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let watchdog: ReturnType<typeof setTimeout> | undefined;
    let disposed = false;
    let attempts = 0;
    let retryPending = false;
    const stopClock = pollWhenVisible(() => setNow(Date.now()), 1000);

    const connect = () => {
      if (disposed) return;
      clearTimeout(retry);
      retry = undefined;
      retryPending = false;
      setStatus(attempts === 0 ? 'connecting' : 'reconnecting');
      setQuotes({});
      // Only the current socket may schedule a reconnect, and only
      // once: a stale socket's late close/error (or a duplicate close)
      // must not spawn a second live socket whose frames then race the
      // replacement, nor leak a retry timer cleanup cannot cancel.
      const scheduleRetry = (source?: WebSocket) => {
        if (disposed || retryPending || (source && socket !== source)) return;
        clearTimeout(watchdog);
        retryPending = true;
        setStatus('reconnecting');
        attempts += 1;
        retry = setTimeout(connect, Math.min(15_000, 1000 * 2 ** Math.min(attempts, 4)));
      };
      try {
        const current = new WebSocket('wss://stream.binance.com:9443/stream?streams=btcusdt@ticker/ethusdt@ticker/solusdt@ticker/bnbusdt@ticker/xrpusdt@ticker');
        socket = current;
        // Reconnect a silent connection as well as a closed one.
        const armWatchdog = () => {
          clearTimeout(watchdog);
          watchdog = setTimeout(() => { if (!disposed && socket === current) current.close(); }, staleAfterMs);
        };
        armWatchdog();
        current.onopen = () => {
          if (disposed || socket !== current) return;
          setStatus('connected');
          armWatchdog();
        };
        current.onmessage = event => {
          // Frames from a superseded socket are stale by definition:
          // they must not overwrite fresh quotes, reset backoff, or
          // re-arm (clear) the replacement socket's watchdog.
          if (disposed || socket !== current) return;
          try {
            // Bounded, strict-decimal frames only (as in angel.ts):
            // Number() would otherwise accept hex/exponent/whitespace
            // spellings ('0x10', '1e3', ' 10 ') as a fabricated price,
            // and an unbounded frame/change could stall rendering.
            if (typeof event.data !== 'string' || event.data.length > 8192) return;
            const d = JSON.parse(event.data)?.data;
            if (!d || !symbols.includes(d.s)
              || typeof d.c !== 'string' || d.c.length > 32 || !/^\d+(\.\d+)?$/.test(d.c)
              || typeof d.P !== 'string' || d.P.length > 32 || !/^-?\d+(\.\d+)?$/.test(d.P)) return;
            const price = Number(d.c), change = Number(d.P), receivedAt = Date.now();
            if (!Number.isFinite(change) || Math.abs(change) > 100_000) return;
            // Shared market-data gate: trusted source, positive finite
            // price, fresh event time. The +5s clock-skew allowance is
            // folded into the policy window so the accepted event-time
            // range is unchanged: [receivedAt - staleAfterMs, +5s].
            const gated = validateMarketObservation(
              { symbol: d.s, source: 'binance-spot', price, timestampMs: d.E },
              { nowMs: receivedAt + 5000, maxAgeMs: staleAfterMs + 5000, trustedSources: ['binance-spot'] },
            );
            if (!gated.accepted) return;
            attempts = 0;
            armWatchdog();
            setNow(receivedAt);
            setQuotes(previous => ({ ...previous, [d.s]: { price, change, receivedAt } }));
          } catch { /* Ignore malformed upstream frames. */ }
        };
        current.onerror = () => {
          if (disposed || socket !== current) return;
          setStatus('reconnecting');
          current.close();
        };
        current.onclose = () => scheduleRetry(current);
      } catch {
        scheduleRetry();
      }
    };
    connect();
    return () => {
      disposed = true;
      stopClock();
      clearTimeout(retry);
      clearTimeout(watchdog);
      if (socket) {
        socket.onopen = socket.onmessage = socket.onerror = socket.onclose = null;
        socket.close();
        socket = null;
      }
    };
  }, []);

  const live = status === 'connected' && Object.values(quotes).some(q => now - q.receivedAt < staleAfterMs);
  const label = live ? 'LIVE TICKS' : status === 'connected' ? 'WAITING FOR FRESH TICKS'
    : status === 'connecting' ? 'CONNECTING' : 'RECONNECTING';
  if (compact) {
    // Photo topbar ticker: same real Binance Spot stream, inline.
    // A stale or missing tick renders a dash, never a held price.
    return <section className="topbar-ticker" aria-label="Live crypto prices">
      {symbols.map(symbol => {
        const q = quotes[symbol];
        const fresh = live && q && now - q.receivedAt < staleAfterMs;
        return <div key={symbol} aria-label={symbol}>
          <small>{symbol.replace('USDT', '/USDT')}</small>
          <strong>{fresh ? `$${q.price.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 4 })}` : '—'}</strong>
          <em className={fresh ? (q.change >= 0 ? 'up' : 'down') : ''}>{fresh ? `${q.change >= 0 ? '+' : ''}${q.change.toFixed(2)}%` : 'waiting'}</em>
        </div>;
      })}
      <span role="status" className={live ? 'feed-live' : 'feed-wait'}>● {label}</span>
    </section>;
  }
  return <section className="live-feed-panel" aria-label="Live crypto prices">
    <div className="live-feed-head"><b>LIVE CRYPTO · BINANCE SPOT</b><span role="status" className={live ? 'feed-live' : 'feed-wait'}>● {label}</span></div>
    <div className="live-feed-quotes">{symbols.map(symbol => {
      const q = quotes[symbol];
      const fresh = live && q && now - q.receivedAt < staleAfterMs;
      return <div key={symbol} aria-label={symbol}>
        <small>{symbol.replace('USDT', ' / USDT')}</small>
        <strong>{fresh ? q.price.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 4 }) : '—'}</strong>
        <em className={fresh ? (q.change >= 0 ? 'up' : 'down') : ''}>{fresh ? `${q.change >= 0 ? '+' : ''}${q.change.toFixed(2)}%` : 'Waiting for fresh tick'}</em>
      </div>;
    })}</div>
    <small className="feed-disclaimer">Live exchange feed when connected · Binance Spot only · Separate source from backend price history · No orders submitted</small>
  </section>;
}
