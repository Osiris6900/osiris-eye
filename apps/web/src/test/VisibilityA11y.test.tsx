import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { pollWhenVisible } from '../visibility';
import { App } from '../main';

vi.mock('../LiveCryptoTape', () => ({ default: () => null }));
vi.mock('../MarketMechanics', () => ({ default: () => null }));
vi.mock('../PaperPipelinePanel', () => ({ PaperPipelinePanel: () => null }));
vi.mock('../IntelligencePanel', () => ({ IntelligencePanel: () => null }));

function setVisibility(state: string) {
  Object.defineProperty(document, 'visibilityState', { value: state, configurable: true });
  document.dispatchEvent(new Event('visibilitychange'));
}

beforeEach(() => { vi.useFakeTimers(); setVisibility('visible'); localStorage.clear(); });
afterEach(() => { vi.useRealTimers(); setVisibility('visible'); });

it('pollWhenVisible skips hidden ticks, refreshes on return, and cleans up', () => {
  const callback = vi.fn();
  const stop = pollWhenVisible(callback, 5000);
  act(() => { vi.advanceTimersByTime(5000); });
  expect(callback).toHaveBeenCalledTimes(1);
  setVisibility('hidden');
  act(() => { vi.advanceTimersByTime(20000); });
  expect(callback).toHaveBeenCalledTimes(1);
  setVisibility('visible');
  expect(callback).toHaveBeenCalledTimes(2);
  stop();
  act(() => { vi.advanceTimersByTime(20000); });
  setVisibility('hidden'); setVisibility('visible');
  expect(callback).toHaveBeenCalledTimes(2);
});

it('app offers a skip link to the main landmark and nav buttons never submit', () => {
  render(<App />);
  expect(screen.getByRole('link', { name: 'Skip to main content' }))
    .toHaveAttribute('href', '#main-content');
  expect(screen.getByRole('main')).toHaveAttribute('id', 'main-content');
  // Workspace nav + dashboard refresh/disconnect are not submit buttons;
  // only the explicit Connect button submits its form.
  for (const name of ['Dashboard', 'Settings', 'Refresh dashboard', 'Disconnect dashboard']) {
    expect(screen.getByRole('button', { name })).toHaveAttribute('type', 'button');
  }
  expect(screen.getByRole('button', { name: 'Connect dashboard' }))
    .toHaveAttribute('type', 'submit');
});

it('navigation moves focus to the new page heading, not on first load', () => {
  render(<App />);
  expect(document.activeElement).toBe(document.body);
  fireEvent.click(screen.getByRole('button', { name: 'Paper Trading' }));
  expect(document.activeElement).toBe(
    screen.getByRole('heading', { level: 1, name: 'Paper Trading' }));
});
