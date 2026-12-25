import React, { Suspense, lazy, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';
import { DashboardWorkspace } from './DashboardWorkspace';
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

const nav = ['Dashboard', 'Live Markets', 'Options Chain', 'AI Signals', 'Strategy Lab', 'Backtesting', 'Paper Trading', 'Live Trading', 'Risk Management', 'Market Regime', 'Global Markets', 'News & Sentiment', 'Reports', 'Settings'];
const icons = ['▦', '⌁', '▤', '✧', '⌘', '◷', '▣', '⇄', '⚖', '◉', '◎', '▧', '▤', '⚙'];

export function App() {
  const [authorization, setAuthorization] = useState('');
  const [active, setActive] = useState('Dashboard');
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
      <div className="brand"><div className="brand-mark">✧</div><div><b>OSIRIS-EYE</b><small>P2P TRADING NETWORK</small></div></div>
      <div className="side-label">WORKSPACE</div>
      <nav aria-label="Workspace">{nav.map((page, i) => <button type="button" key={page} aria-label={page} onClick={() => setActive(page)} onMouseEnter={() => preloadWorkspace(page)} onFocus={() => preloadWorkspace(page)} className={active === page ? 'selected' : ''} aria-current={active === page ? 'page' : undefined}>
        <span aria-hidden="true">{icons[i]}</span>{page === 'Paper Trading' && <em className="live-badge">LIVE</em>}{page}{page === 'Live Trading' && <em>LOCKED</em>}
      </button>)}</nav>
      <div className="paper-mode-card">
        <p className="paper-mode-title">Paper Trading Mode <span className="live-badge">LIVE</span></p>
        <p>Practice with virtual funds. No real capital at risk.</p>
        <p className="paper-mode-balance">Virtual balance: verified paper equity on the Dashboard — no demo balance is shown.</p>
      </div>
      <div className="system-card"><small>SYSTEM STATUS</small>
        <p><i className="unknown"/>Health · See backend snapshot</p>
        <p><i className="unknown"/>Research · Requires authorization</p>
        <p><i className="amber"/>Live execution · Disabled</p>
      </div>
    </aside>
    <main className="main" id="main-content" tabIndex={-1}>
      <header className="topbar dashboard-topbar"><strong>OSIRIS-EYE / P2P TRADING NETWORK</strong><span className="overview-badge topbar-paper-pill">Paper Trading</span><a className="admin-control-pill" href="/admin.html">Admin Control Centre</a></header>
      <div className="demo-banner"><span>● PAPER RESEARCH ONLY</span><span>Backend snapshots carry source and time · Live execution disabled</span></div>
      <div className="section-heading"><div><small>MARKETS / RESEARCH / OPERATIONS</small><h1 ref={heading} tabIndex={-1}>{active === 'Dashboard' ? 'Trading Intelligence Dashboard' : active}</h1></div><span className="market-open">● RESEARCH MODE</span></div>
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
