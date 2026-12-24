import './angel.css';

/**
 * Angel interface page logic, extracted from the inline <script> that
 * used to live in angel.html so the page can ship under the same
 * build-time Content-Security-Policy as index/admin
 * (`script-src 'self'`, no 'unsafe-inline'). Read-only public trade
 * tape display: no orders, no credentials, paper-only.
 */
export const ANGEL_TRADE_ENDPOINT =
  'wss://stream.binance.com:9443/ws/btcusdt@trade';

export interface AngelTrade {
  price: number;
  quantity: number;
}

/** Strictly validate one public trade frame; anything else is dropped. */
export function parseAngelTrade(data: unknown, nowMs: number = Date.now()): AngelTrade | null {
  if (typeof data !== 'string' || data.length > 8192) return null;
  let frame: unknown;
  try {
    frame = JSON.parse(data);
  } catch {
    return null;
  }
  if (typeof frame !== 'object' || frame === null) return null;
  const { e, s, p, q, T } = frame as Record<string, unknown>;
  if (e !== 'trade' || s !== 'BTCUSDT') return null;
  // Binance sends plain decimal strings. Reject coercible non-strings
  // (Number(true) === 1, Number(null) === 0, Number([]) === 0) and
  // non-decimal spellings (hex, whitespace, exponents) outright
  // instead of displaying a fabricated price/quantity.
  const decimal = (value: unknown): number | null =>
    typeof value === 'string' && value.length <= 32 &&
    /^\d+(\.\d+)?$/.test(value) ? Number(value) : null;
  const price = decimal(p);
  const quantity = decimal(q);
  if (price === null || quantity === null) return null;
  // Freshness is anchored on the trade time (T), not arrival: a
  // replayed/delayed frame must not render as a live price or reset
  // the stale clock. Binance trade frames always carry T (epoch ms).
  if (typeof T !== 'number' || !Number.isSafeInteger(T) || T <= 0
      || !Number.isFinite(nowMs) || T > nowMs + 5000 || nowMs - T > 30_000) return null;
  // Same magnitude ceiling as the market-data gate / paper signal
  // (1e15): a 32-digit decimal string is finite yet fabricated, and
  // must not render as a BTC price or drive the pulse intensity.
  if (!Number.isFinite(price) || price <= 0 || price > 1e15) return null;
  if (!Number.isFinite(quantity) || quantity < 0 || quantity > 1e15) return null;
  return { price, quantity };
}

export function formatAngelPrice(price: number): string {
  // Never render $NaN/$∞/a fabricated magnitude as a price.
  if (!Number.isFinite(price) || price <= 0 || price > 1e15) return '—';
  return new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: 'USD',
  }).format(price);
}

function initAngelPage(): void {
  const price = document.getElementById('price');
  const connection = document.getElementById('connection');
  const dot = document.getElementById('dot');
  const age = document.getElementById('age');
  const canvas = document.getElementById('neural');
  if (!price || !connection || !dot || !age) return;

  let lastTrade = 0;
  let intensity = 0;
  let retry = 1500;
  let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
  let watchdog: ReturnType<typeof setTimeout> | undefined;
  let socket: WebSocket | null = null;

  function connect(): void {
    connection!.textContent = 'Connecting to public trade feed…';
    const ws = new WebSocket(ANGEL_TRADE_ENDPOINT);
    socket = ws;
    // Silent-socket watchdog (as in LiveCryptoTape): a socket that
    // opens but never delivers a valid trade — or hangs mid-stream —
    // must reconnect instead of sitting "stale" forever. Only a
    // valid trade re-arms it and resets backoff; a flapping server
    // that opens then drops must not reset retry to the minimum.
    const armWatchdog = () => {
      clearTimeout(watchdog);
      watchdog = setTimeout(() => { if (socket === ws) ws.close(); }, 15_000);
    };
    armWatchdog();
    ws.onopen = () => {
      if (socket !== ws) return;
      connection!.textContent = 'Connected · public trade feed';
      dot!.style.background = '#22c55e';
    };
    ws.onmessage = ({ data }: MessageEvent) => {
      if (socket !== ws) return;
      const trade = parseAngelTrade(data);
      if (!trade) return;
      retry = 1500;
      armWatchdog();
      price!.textContent = formatAngelPrice(trade.price);
      // Recover the status line after a stale period: a fresh trade
      // must not keep reading "Stale trade feed".
      connection!.textContent = 'Connected · public trade feed';
      dot!.style.background = '#22c55e';
      lastTrade = Date.now();
      intensity = Math.min(1, trade.quantity / 2);
    };
    ws.onerror = () => { if (socket === ws) ws.close(); };
    ws.onclose = () => {
      // A superseded socket's late close must not schedule a second
      // reconnect racing its replacement.
      if (socket !== ws) return;
      socket = null;
      clearTimeout(watchdog);
      dot!.style.background = '#a55';
      connection!.textContent = 'Disconnected · retrying';
      clearTimeout(reconnectTimer);
      reconnectTimer = setTimeout(connect, retry);
      retry = Math.min(30000, retry * 2);
    };
  }
  connect();

  setInterval(() => {
    if (document.visibilityState === 'hidden') return;
    age.textContent = lastTrade
      ? ((Date.now() - lastTrade) / 1000).toFixed(1) + 's'
      : '—';
    if (lastTrade && Date.now() - lastTrade > 10000) {
      dot.style.background = '#eab308';
      connection.textContent = 'Stale trade feed';
    }
  }, 1000);

  if (!(canvas instanceof HTMLCanvasElement)) return;
  const canvasEl: HTMLCanvasElement = canvas;
  const ctx = canvasEl.getContext('2d');
  if (!ctx) return;
  let phase = 0;
  function draw(): void {
    ctx!.clearRect(0, 0, canvasEl.width, canvasEl.height);
    ctx!.strokeStyle = '#00f7ff';
    ctx!.lineWidth = 2;
    ctx!.beginPath();
    const amplitude = 8 + intensity * 44;
    for (let x = 0; x < canvasEl.width; x++) {
      const y =
        canvasEl.height / 2 +
        Math.sin(x * 0.045 + phase) *
          amplitude *
          Math.sin((Math.PI * x) / canvasEl.width);
      if (x) ctx!.lineTo(x, y);
      else ctx!.moveTo(x, y);
    }
    ctx!.stroke();
    // Wrap phase: unbounded growth degrades Math.sin precision on a
    // page left open for days.
    phase = (phase + 0.04) % (Math.PI * 2);
    intensity *= 0.985;
    requestAnimationFrame(draw);
  }
  if (!matchMedia('(prefers-reduced-motion: reduce)').matches) draw();
}

// Only auto-start on the angel page itself (elements present), so the
// pure helpers above stay importable from tests without side effects.
if (typeof document !== 'undefined' && document.getElementById('price')) {
  initAngelPage();
}
