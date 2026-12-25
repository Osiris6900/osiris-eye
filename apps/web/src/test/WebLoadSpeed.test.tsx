import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';

// Count how often each lazy workspace module is actually loaded, so the
// tests can prove intent (hover/focus) warms the chunk before any click.
const loads = vi.hoisted(() => ({ trading: 0, research: 0 }));
vi.mock('../TradingConnections', () => {
  loads.trading += 1;
  return { TradingConnections: () => null };
});
vi.mock('../ResearchWorkspace', () => {
  loads.research += 1;
  return { ResearchWorkspace: () => null };
});
vi.mock('../LiveCryptoTape', () => ({ default: () => null }));
vi.mock('../MarketMechanics', () => ({ default: () => null }));
vi.mock('../PaperPipelinePanel', () => ({ PaperPipelinePanel: () => null }));
vi.mock('../IntelligencePanel', () => ({ IntelligencePanel: () => null }));

import { App, preloadWorkspace } from '../main';

it('preloads the Live Trading chunk on nav hover without navigating', async () => {
  render(<App />);
  expect(loads.trading).toBe(0);
  fireEvent.mouseEnter(screen.getByRole('button', { name: /Live Trading/ }));
  await waitFor(() => expect(loads.trading).toBeGreaterThan(0));
  // Preload is code-only: still on Dashboard, paper banner untouched,
  // and the setup workspace has not rendered.
  expect(screen.getByRole('heading', { name: 'Trading Intelligence Dashboard' })).toBeInTheDocument();
  expect(screen.getByText(/PAPER RESEARCH ONLY/)).toBeInTheDocument();
});

it('preloads the Research chunk on nav focus without navigating', async () => {
  render(<App />);
  expect(loads.research).toBe(0);
  fireEvent.focus(screen.getByRole('button', { name: /Strategy Lab/ }));
  await waitFor(() => expect(loads.research).toBeGreaterThan(0));
  expect(screen.getByRole('heading', { name: 'Trading Intelligence Dashboard' })).toBeInTheDocument();
});

it('preloadWorkspace is a no-op for eager and unknown pages', () => {
  expect(() => preloadWorkspace('Dashboard')).not.toThrow();
  expect(() => preloadWorkspace('No Such Page')).not.toThrow();
  // Idempotent: a second intent for an already-warmed page is fine.
  expect(() => preloadWorkspace('Live Trading')).not.toThrow();
});
