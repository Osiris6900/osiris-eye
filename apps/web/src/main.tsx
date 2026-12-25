import React, { Suspense, lazy, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';
import { DashboardWorkspace } from './DashboardWorkspace';
import LiveCryptoTape from './LiveCryptoTape';
import { ErrorBoundary } from './ErrorBoundary';

// Only the default Dashboard workspace ships in the initial bundle.
// The setup/research/mechanics workspaces (and their CSS) load on
// first navigation, so the landing page parses and runs less code.
const loadLiveTradingSetup = () => import('./LiveTradingSetup')
  .then(module => ({ default: module.LiveTradingSetup }));
const loadTradingConnections = () => import('./TradingConnections')
  .then(module => ({ default: module.TradingConnections }));
const loadResearchWorkspace = () => import('./ResearchWorkspace')
  .then(module => ({ default: module.ResearchWorkspace }));
const loadSecuritySetup = () => import('./SecuritySetup')
  .then(module => ({ default: module.SecuritySetup }));
const loadMarketMechanics = () => import('./MarketMechanics');
const LiveTradingSetup = lazy(loadLiveTradingSetup);
const TradingConnections = lazy(loadTradingConnections);
const ResearchWorkspace = lazy(loadResearchWorkspace);
const SecuritySetup = lazy(loadSecuritySetup);
const MarketMechanics = lazy(loadMarketMechanics);

// Warm a workspace chunk when the user shows intent (nav hover or
// keyboard focus) so the click that follows does not wait on the
// network. This only downloads code: it renders nothing, fetches no
// data, and changes no authorization or paper-only state. A failed
// preload is swallowed and forgotten so a later intent can retry;
// the lazy render path still surfaces real chunk failures.
const workspaceLoaders: Record<string, Array<() => Promise<unknown>>> = {
  'Live Trading': [loadTradingConnections, loadLiveTradingSetup],
  Settings: [loadTradingConnections, loadSecuritySetup, loadLiveTradingSetup],
  'Strategy Lab': [loadResearchWorkspace, loadMarketMechanics],
  Backtesting: [loadResearchWorkspace],
  Reports: [loadResearchWorkspace],
};
const preloadedWorkspaces = new Set<string>();
export function preloadWorkspace(page: string): void {
  const loaders = workspaceLoaders[page];
  if (!loaders || preloadedWorkspaces.has(page)) return;
  preloadedWorkspaces.add(page);
  for (const load of loaders) {
    void load().catch(() => { preloadedWorkspaces.delete(page); });
  }
}

// Photo-layout sidebar labels mapped onto the real workspaces. The
// accessible name stays the workspace page so navigation semantics do
// not change; labels with no dedicated workspace (Orders, Wallet,
// History) land on the paper/reports workspace that holds that data,
// and no badge count is invented for them.
const navItems: { label: string; page: string; icon: string; badge?: string; aria?: string }[] = [
  { label: 'Overview', page: 'Dashboard', icon: '▦' },
  { label: 'Trading', page: 'Live Markets', icon: '⌁' },
  { label: 'P2P Network', page: 'Global Markets', icon: '⬡' },
  { label: 'Paper Trading', page: 'Paper Trading', icon: '▤', badge: 'LIVE' },
  { label: 'Markets', page: 'Market Regime', icon: '◎' },
  { label: 'Orders', page: 'Paper Trading', icon: '▣', aria: 'Orders (Paper Trading)' },
  { label: 'Wallet', page: 'Paper Trading', icon: '◍', aria: 'Wallet (Paper Trading)' },
  { label: 'Risk Center', page: 'Risk Management', icon: '⛨' },
  { label: 'Analytics', page: 'Reports', icon: '▥' },
  { label: 'History', page: 'Reports', icon: '◷', aria: 'History (Reports)' },
  { label: 'Settings', page: 'Settings', icon: '⚙' },
];
const morePages = ['Options Chain', 'AI Signals', 'Strategy Lab', 'Backtesting', 'Live Trading', 'News & Sentiment'];
const allPages = [...new Set([...navItems.map(item => item.page), ...morePages])];

export function App() {
  const [authorization, setAuthorization] = useState('');
  const [active, setActive] = useState('Dashboard');
  const [activeNav, setActiveNav] = useState('Overview');
  const [query, setQuery] = useState('');
  const [now, setNow] = useState(() => new Date());
  const searchInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const timer = setInterval(() => setNow(new Date()), 1000);
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault(); searchInput.current?.focus();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => { clearInterval(timer); window.removeEventListener('keydown', onKey); };
  }, []);
  const go = (label: string, page: string) => { setActiveNav(label); setActive(page); setQuery(''); };
  const suggestions = query.trim()
    ? allPages.filter(page => page.toLowerCase().includes(query.trim().toLowerCase())).slice(0, 6)
    : [];
  const heading = useRef<HTMLHeadingElement>(null);
  const firstRender = useRef(true);
  // SPA navigation: move focus to the new page heading so keyboard and
  // screen-reader users land on the new content instead of staying on
  // the nav button with no announcement. Never on first load.
  useEffect(() => {
    if (firstRender.current) { firstRender.current = false; return; }
    heading.current?.focus();
  }, [active]);
  return <div className="app-shell">
    <a className="skip-link" href="#main-content">Skip to main content</a>
    <aside className="sidebar">
      <div className="brand"><div className="brand-mark" aria-hidden="true">◉</div><div><b>OSIRIS-EYE</b><small>P2P TRADING NETWORK</small></div></div>
      <nav aria-label="Workspace">{navItems.map(item => <button type="button" key={item.label} aria-label={item.aria ?? item.page} onClick={() => go(item.label, item.page)} onMouseEnter={() => preloadWorkspace(item.page)} onFocus={() => preloadWorkspace(item.page)} className={activeNav === item.label ? 'selected' : ''} aria-current={activeNav === item.label ? 'page' : undefined}>
        <span aria-hidden="true">{item.icon}</span>{item.badge && <em className="live-badge nav-badge">{item.badge}</em>}{item.label}
      </button>)}</nav>
      <details className="more-nav"><summary>More workspaces</summary>
        {morePages.map(page => <button type="button" key={page} aria-label={page} onClick={() => go(page, page)} onMouseEnter={() => preloadWorkspace(page)} onFocus={() => preloadWorkspace(page)} className={activeNav === page ? 'selected' : ''} aria-current={activeNav === page ? 'page' : undefined}>
          <span aria-hidden="true">✧</span>{page}{page === 'Live Trading' && <em>LOCKED</em>}
        </button>)}
      </details>
      <div className="paper-mode-card">
        <p className="paper-mode-title">Paper Trading Mode <span className="mode-switch" aria-hidden="true"><i/></span></p>
        <p>Practice with virtual funds. No real capital at risk.</p>
        <p className="paper-mode-balance">Virtual Balance<br/><b>Verified equity on Overview</b> <span aria-hidden="true">◉</span><br/><small>No demo balance is shown.</small></p>
      </div>
      <div className="operator-card">
        <span className="operator-avatar" aria-hidden="true">◉</span>
        <div><b>Local Operator</b><small>Paper-only · this computer</small></div>
      </div>
      <div className="sidebar-foot"><span aria-hidden="true">?</span><span>EN / USD</span></div>
    </aside>
    <main className="main" id="main-content" tabIndex={-1}>
      <header className="topbar dashboard-topbar">
        <div className="searchbox photo-search">
          <span aria-hidden="true">⌕</span>
          <input ref={searchInput} value={query} onChange={event => setQuery(event.target.value)}
            onKeyDown={event => { if (event.key === 'Enter' && suggestions[0]) go(suggestions[0], suggestions[0]); }}
            placeholder="Search pairs, peers, countries..." aria-label="Search workspaces"/>
          <kbd>⌘K</kbd>
          {suggestions.length > 0 && <div className="search-results">
            {suggestions.map(page => <button type="button" key={page} onClick={() => go(page, page)}>{page}<small>workspace</small></button>)}
          </div>}
        </div>
        <LiveCryptoTape compact/>
        <span className="topbar-global">◎ Global</span>
        <span className="topbar-clock">{now.toISOString().slice(11, 19)} UTC<small>{now.toUTCString().slice(0, 16)}</small></span>
        <span className="overview-badge topbar-paper-pill">▣ Paper Trading</span>
        <a className="admin-control-pill" href="/admin.html">Admin Control Centre</a>
        <span className="operator-avatar topbar-avatar" aria-hidden="true">◉</span>
      </header>
      <div className="demo-banner"><span>● PAPER RESEARCH ONLY</span><span>Backend snapshots carry source and time · Live execution disabled</span></div>
      <div className={active === 'Dashboard' ? 'section-heading section-heading-slim' : 'section-heading'}><div><small>MARKETS / RESEARCH / OPERATIONS</small><h1 ref={heading} tabIndex={-1}>{active === 'Dashboard' ? 'Trading Intelligence Dashboard' : active}</h1></div><span className="market-open">● RESEARCH MODE</span></div>
      {/* A failed lazy chunk must not take the whole app (and its
          navigation) down: contain it to the workspace and reset on
          navigation so other workspaces stay usable. */}
      <ErrorBoundary scope="workspace" resetKey={active}>
      <Suspense fallback={<p role="status" aria-busy="true">Loading workspace…</p>}>
      {active === 'Live Trading' || active === 'Settings' ? <>
        <TradingConnections key={authorization} authorization={authorization}/>
        {active === 'Settings' && <SecuritySetup authorization={authorization} onAuthorization={setAuthorization}/>}
        <LiveTradingSetup/>
      </> : active === 'Strategy Lab' || active === 'Backtesting' || active === 'Reports' ?
        <><ResearchWorkspace page={active} authorization={authorization} onAuthorization={setAuthorization}/>
          {active === 'Strategy Lab' && <MarketMechanics/>}</> :
        <DashboardWorkspace page={active} authorization={authorization} onAuthorization={setAuthorization}/>}
      </Suspense>
      </ErrorBoundary>
      <footer>OSIRIS-EYE · P2P TRADING NETWORK <span>PAPER ONLY · LIVE EXECUTION DISABLED</span></footer>
    </main>
  </div>;
}
const root = document.getElementById('root');
if (root) createRoot(root).render(<React.StrictMode><ErrorBoundary><App/></ErrorBoundary></React.StrictMode>);
