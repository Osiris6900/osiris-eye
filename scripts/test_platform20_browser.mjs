import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { createHmac } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { dirname, resolve, join } from 'node:path';
const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const fixtureDir = process.env.OSIRIS_BROWSER_FIXTURE_DIR;
if (!fixtureDir) throw new Error('OSIRIS_BROWSER_FIXTURE_DIR is required');
const artifactDir = process.env.OSIRIS_BROWSER_ARTIFACTS || join(fixtureDir, 'artifacts');
await mkdir(artifactDir, {recursive:true});

const fixture = JSON.parse(await readFile(join(fixtureDir, 'fixture.json'), 'utf8'));
const pages = await (await fetch(`http://127.0.0.1:${process.env.OSIRIS_BROWSER_DEBUG_PORT || '19222'}/json/list`)).json();
const target = pages.find(page => page.type === 'page');
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
let sequence = 0;
const pending = new Map();
ws.onmessage = message => {
  const data = JSON.parse(message.data);
  if (!data.id) return;
  const entry = pending.get(data.id);
  pending.delete(data.id);
  if (data.error) entry.reject(new Error(data.error.message)); else entry.resolve(data.result);
};
function call(method, params = {}) {
  return new Promise((resolve, reject) => { const id = ++sequence; pending.set(id, { resolve, reject }); ws.send(JSON.stringify({ id, method, params })); });
}
async function evaluate(expression) {
  const result = await call('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
  if (result.exceptionDetails) {
    const detail = result.exceptionDetails.exception?.description || result.exceptionDetails.text || 'unknown';
    throw new Error('Browser evaluation failed: ' + detail);
  }
  return result.result.value;
}
// Workspaces are code-split (React.lazy) and the Vite dev server transforms
// modules on first load, so on a loaded CI runner a control can legitimately
// appear seconds after navigation. Every interaction therefore polls for its
// target instead of assuming a synchronous render: an immediate lookup raced
// the lazy chunk load and failed the web-browser job on main (b1777e0) even
// though the identical tree had passed on the PR head. Polling only waits
// longer for the same assertions; it does not weaken any check.
const WAIT_ATTEMPTS = 300; // 300 x 100ms = 30s per wait
async function wait(expression, label) {
  for (let attempt = 0; attempt < WAIT_ATTEMPTS; attempt++) {
    if (await evaluate(expression)) return;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  let snippet = '';
  try { snippet = String(await evaluate(`document.body?.textContent.replace(/\\s+/g, ' ').slice(0, 500)`)); } catch { /* diagnostics only */ }
  throw new Error('Timed out: ' + label + (snippet ? ' | page: ' + snippet : ''));
}
async function click(text) {
  for (let attempt = 0; attempt < WAIT_ATTEMPTS; attempt++) {
    const found = await evaluate(`(() => {const b = [...document.querySelectorAll('button')].find(b => b.getAttribute('aria-label') === ${JSON.stringify(text)} || b.textContent.trim().endsWith(${JSON.stringify(text)})); if (!b || b.disabled) return false; b.click(); return true;})()`);
    if (found) return;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error('Button unavailable: ' + text);
}
async function clickNav(page) {
  for (let attempt = 0; attempt < WAIT_ATTEMPTS; attempt++) {
    const found = await evaluate(`(() => { const b = [...document.querySelectorAll('nav[aria-label="Workspace"] button, .more-nav button')].find(b => b.getAttribute('aria-label') === ${JSON.stringify(page)} || b.textContent.includes(${JSON.stringify(page)})); if (!b) return false; b.click(); return true; })()`);
    if (found) break;
    if (attempt === WAIT_ATTEMPTS - 1) throw new Error('Navigation unavailable: ' + page);
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  // Wait until the nav marks this page current and the lazy workspace chunk
  // has replaced the Suspense fallback, so following assertions inspect the
  // rendered page rather than the loading placeholder.
  await wait(`(() => { const b = document.querySelector('button[aria-current="page"]'); return !!b && (b.getAttribute('aria-label') === ${JSON.stringify(page)} || b.textContent.includes(${JSON.stringify(page)})) && !document.body.textContent.includes('Loading workspace'); })()`, 'workspace render: ' + page);
}
async function input(id, value) {
  await wait(`!!document.getElementById(${JSON.stringify(id)})`, 'input present: ' + id);
  await evaluate(`(() => { const e = document.getElementById(${JSON.stringify(id)}); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e, ${JSON.stringify(value)}); e.dispatchEvent(new Event('input',{bubbles:true})); e.dispatchEvent(new Event('change',{bubbles:true})); })()`);
}
async function selectValue(selector, value) {
  await wait(`!!document.querySelector(${JSON.stringify(selector)})`, 'select present: ' + selector);
  await evaluate(`(() => { const select=document.querySelector(${JSON.stringify(selector)}); Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(select,${JSON.stringify(value)}); select.dispatchEvent(new Event('change',{bubbles:true})); })()`);
}
function code(seed) {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'; let bits = '';
  for (const char of seed) bits += alphabet.indexOf(char).toString(2).padStart(5, '0');
  const key = Buffer.from(bits.match(/.{8}/g).map(byte => parseInt(byte, 2)));
  const counter = Buffer.alloc(8); counter.writeBigUInt64BE(BigInt(Math.floor(Date.now() / 30000)));
  const mac = createHmac('sha1', key).update(counter).digest(); const offset = mac[19] & 15;
  return ((mac.readUInt32BE(offset) & 0x7fffffff) % 1000000).toString().padStart(6, '0');
}

const checks = [];
try {
  await call('Page.enable'); await call('Network.enable');
  await call('Network.setBlockedURLs', { urls: ['https://*'] });
  await call('Page.navigate', { url: `http://127.0.0.1:${process.env.OSIRIS_BROWSER_WEB_PORT || '15173'}` });
  await wait(`!!document.querySelector('.sidebar nav')`, 'app navigation');
  if (await evaluate(`document.body.textContent.includes('7,42,360') || document.body.textContent.includes('Database · Connected')`)) throw new Error('Synthetic dashboard claim visible');
  const withheld = ['798', '1018', '7,42,360', 'Database · Connected', '24,198.60', '82%'];
  for (const page of ['Dashboard', 'AI Signals', 'Paper Trading', 'Options Chain', 'News & Sentiment', 'Live Trading']) {
    await clickNav(page);
    for (const value of withheld) {
      if (await evaluate(`document.body.textContent.includes(${JSON.stringify(value)})`)) throw new Error('Account or demo value visible before authorization on ' + page + ': ' + value);
    }
  }
  if (!await evaluate(`[...document.querySelectorAll('button')].some(b => b.textContent.includes('Activate live trading') && b.disabled)`)) throw new Error('Live trading activation was offered');
  checks.push('unauthenticated navigation withholds account values and keeps live activation disabled');
  await clickNav('Dashboard');
  await input('dashboard-auth', 'Bearer ' + fixture.tokens.viewer);
  await click('Connect dashboard');
  await wait(`document.body.textContent.includes('Access denied for this role')`, 'viewer research denial');
  // Scope the balance check to the account panels: a whole-body substring
  // search false-positives on the rendered snapshot timestamp
  // (generated_at carries microseconds, e.g. "...T12:54:05.945798+00:00"
  // contains '798'), which is not a balance leak. The panels themselves
  // must show the denial and neither canonical value.
  const viewerPanels = await evaluate(`['Canonical paper account', 'Paper portfolio attribution'].map(label => document.querySelector('[aria-label="' + label + '"]')?.textContent || '').join(' ')`);
  if (!viewerPanels.includes('Access denied for this role')) throw new Error('Viewer account panels did not show research denial');
  if (viewerPanels.includes('798') || viewerPanels.includes('1018')) throw new Error('Viewer role received canonical balances');
  await click('Disconnect dashboard');
  await wait(`document.body.textContent.includes('Connect with configured authorization')`, 'dashboard disconnect');
  if (await evaluate(`!!document.querySelector('[aria-label="Canonical paper account"]') || document.body.textContent.includes('Access denied for this role')`)) throw new Error('Disconnected dashboard kept a role or balance');
  checks.push('viewer authorization is denied research balances and disconnect clears them');
  await input('dashboard-auth', 'Bearer ' + fixture.tokens.analyst);
  await click('Connect dashboard');
  await wait(`document.querySelector('[aria-label="Canonical paper account"]')?.textContent.includes('1018')`, 'canonical dashboard valuation');
  if (!await evaluate(`document.querySelector('[aria-label="Canonical paper account"]').textContent.includes('798')`)) throw new Error('Dashboard cash differs from canonical account');
  await wait(`document.querySelector('[aria-label="Paper portfolio attribution"]')?.textContent.includes('BTC-USD') && document.querySelector('[aria-label="Paper portfolio attribution"]').textContent.includes('Strategy tags: not applied')`, 'reconciled paper portfolio attribution');
  checks.push('reconciled paper-book symbol attribution with strategy tags not applied');
  await selectValue('.market-query select', 'browser-fixture');
  await click('Load price history');
  await wait(`!!document.querySelector('[aria-label="BTC-USD recorded candles"]')`, 'real gateway chart');
  if (!await evaluate(`document.querySelector('[aria-label="Market chart"]').textContent.toLowerCase().includes('synthetic')`)) throw new Error('Offline candle provenance missing');
  const dashboardScreenshot = await call('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
  await writeFile(join(artifactDir, 'dashboard-browser.png'), Buffer.from(dashboardScreenshot.data, 'base64'));
  checks.push('dashboard canonical cash/P&L and gateway chart with explicit synthetic provenance');
  for (const [page, phrase] of [['Options Chain', 'Options chain unavailable'], ['Market Regime', 'Market regime unavailable'], ['News & Sentiment', 'News and sentiment unavailable']]) {
    await click(page); await wait(`document.body.textContent.includes(${JSON.stringify(phrase)})`, 'missing-source navigation: ' + page);
  }
  await click('Risk Management');
  await wait(`!!document.querySelector('[aria-label="Risk & alerts"]')`, 'dedicated risk page');
  if (await evaluate(`!!document.querySelector('[aria-label="Canonical paper account"]')`)) throw new Error('Navigation reused unrelated paper page');
  checks.push('dedicated navigation and truthful unavailable options/news/regime states');
  await click('Options Chain'); await click('Load option snapshots');
  await wait(`document.body.textContent.includes('FIXTURE-NIFTY-CALL')`, 'persisted source-governed option chain');
  if (!await evaluate(`document.querySelector('[aria-label="Options chain source"]').textContent.includes('SYNTHETIC')`)) throw new Error('Options provenance missing');
  await click('News & Sentiment'); await click('Load news snapshots');
  await wait(`document.body.textContent.includes('Offline fixture research headline')`, 'persisted news snapshot');
  await click('Market Regime');
  await selectValue('.market-query select', 'browser-fixture');
  await click('Run regime diagnostic');
  await wait(`document.body.textContent.includes('Descriptive regime: ranging')`, 'gateway-bound regime diagnostic');
  checks.push('source-governed options/news and historical regime diagnostic preserve synthetic and unapproved provenance');
  await click('Paper Trading');
  await wait(`!!document.querySelector('[aria-label="Canonical paper account"]')`, 'paper account page');
  const corruption = spawnSync(process.env.OSIRIS_TEST_PYTHON || 'python3', ['-c',
    "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute(\"UPDATE paper_exec_meta SET cash='999999'\"); c.commit(); c.close()", fixture.execution_database], { cwd: root, encoding: 'utf8', timeout: 10000 });
  if (corruption.status !== 0) throw new Error('Disposable corruption fixture failed');
  await click('Refresh dashboard');
  await wait(`document.querySelector('[aria-label="Canonical paper account"]')?.textContent.includes('Verified paper accounting unavailable')`, 'withheld corrupted dashboard account');
  if (await evaluate(`document.querySelector('[aria-label="Canonical paper account"]').textContent.includes('798') || document.body.textContent.includes('999999')`)) throw new Error('Stale or corrupted balance displayed');
  await wait(`document.querySelector('[aria-label="Paper portfolio attribution"]')?.textContent.includes('Portfolio attribution unavailable')`, 'withheld corrupted portfolio attribution');
  if (await evaluate(`document.querySelector('[aria-label="Paper portfolio attribution"]').textContent.includes('BTC-USD')`)) throw new Error('Corrupted portfolio still showed a symbol row');
  checks.push('refresh withholds stale/corrupted canonical accounting and portfolio attribution');
  await click('Settings'); await wait(`!!document.getElementById('security-token')`, 'MFA settings');
  await input('security-token', 'Bearer ' + fixture.tokens.analyst);
  await click('Enroll authenticator'); await wait(`!!document.querySelector('[aria-label="Authenticator setup key"]')`, 'MFA enrollment');
  const seed = await evaluate(`document.querySelector('[aria-label="Authenticator setup key"]').textContent`);
  await input('security-code', code(seed)); await click('Start MFA session');
  await wait(`document.body.textContent.includes('MFA session active')`, 'MFA session');
  checks.push('browser MFA enrollment and session');
  await click('Backtesting'); await wait(`!!document.getElementById('research-signals')`, 'backtest form');
  await click('Run backtest'); await wait(`!!document.querySelector('[aria-label="Research result"]')`, 'real backend backtest');
  if (!await evaluate(`document.querySelector('[aria-label="Research result"]').textContent.includes('previous') || document.querySelector('[aria-label="Research result"]').textContent.includes('signal_alignment')`)) throw new Error('Missing backtest output');
  checks.push('browser backtest with MFA session');
  await click('Strategy Lab'); await wait(`!!document.getElementById('experiment-id')`, 'strategy form');
  await input('experiment-id', 'browser-flow-experiment'); await click('Submit for independent review');
  await wait(`document.querySelector('[aria-label="Research result"]')?.textContent.includes('awaiting_review')`, 'research review request');
  checks.push('browser research request persisted');
  async function api(path, token, body) {
    return evaluate(`(async () => { const r=await fetch('/api/control-plane/'+${JSON.stringify(path)}, {method:'POST',headers:{'Content-Type':'application/json',Authorization:${JSON.stringify(token)}},body:JSON.stringify(${JSON.stringify(body)})}); if(!r.ok) throw new Error('fixture API request failed'); return r.json(); })()`);
  }
  const enrollment = await api('auth/enroll', 'Bearer ' + fixture.tokens.operator, {});
  const operator = await api('auth/login', 'Bearer ' + fixture.tokens.operator, { code: code(enrollment.secret) });
  await click('Reports'); await wait(`!!document.getElementById('research-auth')`, 'reports workspace');
  await input('research-auth', 'Session ' + operator.session_token); await click('Load reports');
  await wait(`document.body.textContent.includes('Approve browser-flow-experiment')`, 'independent review control');
  await click('Approve browser-flow-experiment');
  await wait(`document.querySelector('table')?.textContent.includes('queued')`, 'approved queued job');
  checks.push('independent operator review from browser');
  const worker = spawnSync(process.env.OSIRIS_TEST_PYTHON || 'python3', ['-m', 'osiris_api.control_plane.cli', 'worker', '--once', '--database', fixture.database], {
    cwd: root, encoding: 'utf8', timeout: 30000,
    env: { ...process.env, OSIRIS_PLATFORM_API_URL: `https://127.0.0.1:${process.env.OSIRIS_BROWSER_API_PORT || '18043'}`, OSIRIS_WORKER_SESSION_REF: 'env:OSIRIS_TEST_WORKER_SESSION',
      OSIRIS_TEST_WORKER_SESSION: operator.session_token, SSL_CERT_FILE: fixture.ca },
  });
  if (worker.status !== 0 || !worker.stdout.includes('completed')) throw new Error('Remote HTTPS worker did not complete its job');
  await click('Load reports'); await wait(`document.querySelector('table')?.textContent.includes('completed')`, 'persisted remote worker result');
  checks.push('separate worker claimed and completed job over verified HTTPS');
  await click('Settings');
  await wait(`!!document.getElementById('connection-provider')`, 'Ghost and keyless options');
  await click('Load connection status');
  await wait(`document.body.textContent.includes('Saved mode: Ghost / keyless')`, 'server Ghost default');
  await selectValue('#connection-provider', 'binance-public');
  await evaluate(`[...document.querySelectorAll('.connection-modes label')].find(e => e.textContent.includes('Optional paper broker')).querySelector('input').click()`);
  await click('Apply connection options');
  await wait(`document.body.textContent.includes('Paper broker access is disabled on the server.')`, 'optional paper broker saved without activation');
  if (!await evaluate(`document.querySelector('[aria-label="Ghost, keyless and broker connections"]').textContent.includes('No order was placed.')`)) throw new Error('Broker selection did not remain non-executing');
  if (!await evaluate(`document.querySelector('[aria-label="Ghost, keyless and broker connections"] button:last-of-type').disabled`)) throw new Error('Unconfigured broker probe offered');
  await evaluate(`document.querySelector('.connection-modes input').click()`);
  await click('Apply connection options');
  await wait(`document.body.textContent.includes('Saved mode: Ghost / keyless')`, 'broker disconnected in Ghost preferences');
  await click('Risk Management'); await wait(`!!document.querySelector('[aria-label="Risk & alerts"]')`, 'leave options');
  await click('Settings'); await click('Load connection status');
  await wait(`document.getElementById('connection-provider')?.value === 'binance-public' && document.body.textContent.includes('Saved mode: Ghost / keyless')`, 'durable keyless source and Ghost selection');
  if (!await evaluate(`document.getElementById('connection-broker').value === 'none' && document.getElementById('connection-broker').disabled`)) throw new Error('Ghost retained optional broker access');
  checks.push('Ghost/keyless defaults, MFA-protected durable broker options, disabled unconfigured probe and return to Ghost');
  if (await evaluate(`Object.values(localStorage).some(v => v.includes('Session ') || v.includes('session_token'))`)) throw new Error('Credential persisted in browser storage');
  const screenshot = await call('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
  await writeFile(join(artifactDir, 'platform20-browser.png'), Buffer.from(screenshot.data, 'base64'));
  await writeFile(join(artifactDir, 'platform20-browser.json'), JSON.stringify({ checks, status: 'passed', live_execution: false }, null, 2));
  console.log(JSON.stringify({ status: 'passed', checks }));
} finally { ws.close(); }
