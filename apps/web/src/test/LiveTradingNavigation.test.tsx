import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { App } from '../main';

vi.mock('../LiveCryptoTape', () => ({ default: () => null }));
vi.mock('../MarketMechanics', () => ({ default: () => null }));
vi.mock('../PaperPipelinePanel', () => ({ PaperPipelinePanel: () => null }));
vi.mock('../IntelligencePanel', () => ({ IntelligencePanel: () => null }));

beforeEach(() => localStorage.clear());

it.each(['Live Trading', 'Settings'])('opens the setup form from %s', async page => {
  render(<App />);
  fireEvent.click(screen.getByRole('button', { name: new RegExp(page) }));
  // Setup workspace is code-split (React.lazy): await its chunk.
  expect(await screen.findByRole('region', { name: 'Live trading setup' })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Activate live trading' })).toBeDisabled();
  expect(screen.queryByText('AI Trading Signals')).not.toBeInTheDocument();
});
